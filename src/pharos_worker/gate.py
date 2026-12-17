from __future__ import annotations

import logging
import time
from collections.abc import Callable
from typing import Any

from eth_utils import to_checksum_address
from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncEngine

from pharos_chain.conformance import probe_implementation
from pharos_chain.reader import ChainReader
from pharos_common.settings import Settings
from pharos_store import models as m
from pharos_store import repo
from pharos_store.rows import addr_bytes, addr_str

from .operator import notify_admins

log = logging.getLogger(__name__)


REPROBE_INTERVAL_S = 300.0


class FatalStartupError(Exception):
    pass


class GateController:
    """Conformance and upgrade gate. Only an `approved` implementation opens the gate."""

    def __init__(self, engine: AsyncEngine, reader: ChainReader, settings: Settings,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.engine = engine
        self.reader = reader
        self.settings = settings
        self.abi_sha256 = reader.bundle.sha256
        self.clock = clock
        self.crash: Callable[[str], None] = lambda point: None
        self._last_reprobe: float | None = None

    async def startup(self) -> None:
        if self.abi_sha256 != self.settings.abi_sha256:
            raise FatalStartupError("ABI SHA-256 mismatch")
        res = await self.reader.chain_id()
        if not res.ok:
            raise ConnectionError(f"eth_chainId unavailable: {getattr(res, 'kind', res)}")
        if res.value != self.settings.chain_id:
            raise FatalStartupError(f"chain ID {res.value} does not match configured {self.settings.chain_id}")
        async with self.engine.begin() as conn:
            kept = await repo.seed_approved(conn, [addr_bytes(a) for a in self.settings.approved_implementations],
                                            self.abi_sha256)
        for address in kept:
            log.warning("configured implementation stays rejected by an admin decision",
                        extra={"implementation": addr_str(address)})

    async def status_of(self, implementation: str) -> str:
        async with self.engine.connect() as conn:
            row = await repo.get_impl(conn, addr_bytes(implementation))
        return row["gate_status"] if row else "unknown"

    async def evaluate(self, implementation: str, block: int, first_seen_block: int | None = None,
                       upgrade_tx: bytes | None = None) -> str:
        """Return the gate status of an implementation, probing it if it is not approved."""
        impl_b = addr_bytes(implementation)
        async with self.engine.connect() as conn:
            row = await repo.get_impl(conn, impl_b)
        if row is not None and (row["gate_status"] == "approved" or row["decision"] == "rejected"):
            return row["gate_status"]
        async with self.engine.begin() as conn:
            await repo.upsert_impl(conn, impl_b, self.abi_sha256, "probing", first_seen_block=first_seen_block, upgrade_tx=upgrade_tx)
        self._last_reprobe = self.clock()
        report = await probe_implementation(self.reader, implementation, block)
        verdict = report.verdict
        new_status = {"structurally_ok": "structurally_ok", "rejected": "rejected"}.get(verdict, "probing")
        if new_status == "structurally_ok" and self.settings.upgrade_policy == "auto_structural":
            new_status = "approved"
        ci = m.contract_implementation
        async with self.engine.begin() as conn:
            # The upsert never lifts an admin rejection or downgrades an approval made meanwhile.
            await repo.upsert_impl(conn, impl_b, self.abi_sha256, new_status, report=report.to_json())
            await conn.execute(
                update(ci).where(ci.c.address == impl_b, ci.c.gate_status == "approved", ci.c.approved_by.is_(None))
                .values(approved_by="auto_structural", approved_at=func.now())
            )
            stored = (await repo.get_impl(conn, impl_b) or {}).get("gate_status", new_status)
            self.crash("gate:probe_before_commit")
        log.warning(
            "implementation probed",
            extra={"implementation": to_checksum_address(implementation), "verdict": verdict, "gate_status": stored,
                   "missing_selectors": len(report.missing_selectors), "missing_topics": len(report.missing_topics)},
        )
        return stored

    async def apply_decisions(self) -> int:
        """Apply admin approvals and rejections recorded by the bot. Returns the number applied."""
        async with self.engine.begin() as conn:
            decisions = await repo.unapplied_decisions(conn)
            if not decisions:
                return 0
            gate = await repo.get_gate(conn)
            for d in decisions:
                await repo.apply_impl_decision(conn, d, self.abi_sha256)
                impl = addr_str(d["address"])
                log.warning("admin implementation decision applied",
                            extra={"implementation": impl, "decision": d["decision"], "decision_id": d["id"]})
                if d["decision"] != "rejected" or gate is None or gate["implementation"] != d["address"]:
                    continue
                await repo.set_gate(conn, d["address"], False, "implementation rejected by admin", gate["upgrade_block"])
                await notify_admins(conn, self.settings.admin_user_ids, "impl_rejected", f"{d['address'].hex()}:{d['id']}",
                                    "implementation rejected", [
                                        f"Implementation {impl} was rejected by an admin.",
                                        "The upgrade gate stays closed; ingestion and alerts remain paused.",
                                        "The worker keeps checking the proxy. If it is upgraded to another "
                                        "implementation, admins are alerted and can approve that one; events from "
                                        "the period of the rejected implementation are not ingested.",
                                        f"To reverse this, use /approve_impl {impl}.",
                                    ])
            self.crash("gate:decision_before_commit")
        return len(decisions)

    async def resume_probe(self, block: int) -> None:
        """Re-run a probe that a crash or an RPC failure left unfinished while the gate is closed."""
        gate = await self.current()
        if gate is None or gate["is_open"] or gate["halted"]:
            return
        if self._last_reprobe is not None and self.clock() - self._last_reprobe < REPROBE_INTERVAL_S:
            return
        if await self.status_of(addr_str(gate["implementation"]) or "") not in ("unknown", "probing"):
            return
        upgrade_block = gate["upgrade_block"]
        await self.evaluate(addr_str(gate["implementation"]) or "", max(block, upgrade_block or 0))

    async def try_reopen(self) -> bool:
        async with self.engine.begin() as conn:
            gate = await repo.get_gate(conn)
            if gate is None or gate["halted"]:
                return False
            if gate["is_open"]:
                return True
            row = await repo.get_impl(conn, gate["implementation"])
            if row and row["gate_status"] == "approved":
                await repo.set_gate(conn, gate["implementation"], True, None, gate["upgrade_block"])
                impl, upgrade_block = addr_str(gate["implementation"]), gate["upgrade_block"]
                replay = f"Ingestion resumes from block {upgrade_block:,}." if upgrade_block is not None else \
                    "Ingestion resumes."
                await notify_admins(conn, self.settings.admin_user_ids, "gate_reopened",
                                    f"{gate['implementation'].hex()}:{upgrade_block}", "upgrade gate reopened", [
                                        f"Implementation {impl} is approved ({row['approved_by'] or 'unknown'}).",
                                        replay,
                                        "Alerts older than MAX_ALERT_AGE_S are summarised for each user "
                                        "instead of being sent one by one.",
                                    ])
                self.crash("gate:reopen_before_commit")
                log.warning("gate reopened", extra={"implementation": impl, "upgrade_block": upgrade_block})
                return True
        return False

    async def current(self) -> dict[str, Any] | None:
        async with self.engine.connect() as conn:
            return await repo.get_gate(conn)
