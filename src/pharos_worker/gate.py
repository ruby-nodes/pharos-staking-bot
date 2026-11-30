from __future__ import annotations

import logging
from typing import Any

from eth_utils import to_checksum_address
from sqlalchemy.ext.asyncio import AsyncEngine

from pharos_chain.conformance import probe_implementation
from pharos_chain.reader import ChainReader
from pharos_common.settings import Settings
from pharos_store import repo
from pharos_store.rows import addr_bytes, addr_str

log = logging.getLogger(__name__)


class FatalStartupError(Exception):
    pass


class GateController:
    """Conformance and upgrade gate. Only an `approved` implementation opens the gate."""

    def __init__(self, engine: AsyncEngine, reader: ChainReader, settings: Settings) -> None:
        self.engine = engine
        self.reader = reader
        self.settings = settings
        self.abi_sha256 = reader.bundle.sha256

    async def startup(self) -> None:
        if self.abi_sha256 != self.settings.abi_sha256:
            raise FatalStartupError("ABI SHA-256 mismatch")
        res = await self.reader.chain_id()
        if not res.ok:
            raise ConnectionError(f"eth_chainId unavailable: {getattr(res, 'kind', res)}")
        if res.value != self.settings.chain_id:
            raise FatalStartupError(f"chain ID {res.value} does not match configured {self.settings.chain_id}")
        async with self.engine.begin() as conn:
            await repo.seed_approved(conn, [addr_bytes(a) for a in self.settings.approved_implementations], self.abi_sha256)

    async def status_of(self, implementation: str) -> str:
        async with self.engine.connect() as conn:
            row = await repo.get_impl(conn, addr_bytes(implementation))
        return row["gate_status"] if row else "unknown"

    async def evaluate(self, implementation: str, block: int, first_seen_block: int | None = None,
                       upgrade_tx: bytes | None = None) -> str:
        """Return the gate status of an implementation, probing it if it is not approved."""
        impl_b = addr_bytes(implementation)
        status = await self.status_of(implementation)
        if status == "approved":
            return status
        async with self.engine.begin() as conn:
            await repo.upsert_impl(conn, impl_b, self.abi_sha256, "probing", first_seen_block=first_seen_block, upgrade_tx=upgrade_tx)
        report = await probe_implementation(self.reader, implementation, block)
        verdict = report.verdict
        new_status = {"structurally_ok": "structurally_ok", "rejected": "rejected"}.get(verdict, "probing")
        if new_status == "structurally_ok" and self.settings.upgrade_policy == "auto_structural":
            new_status = "approved"
        async with self.engine.begin() as conn:
            await repo.upsert_impl(conn, impl_b, self.abi_sha256, new_status, report=report.to_json())
            if new_status == "approved":
                from sqlalchemy import func, update

                from pharos_store import models as m

                await conn.execute(
                    update(m.contract_implementation)
                    .where(m.contract_implementation.c.address == impl_b)
                    .values(approved_by="auto_structural", approved_at=func.now())
                )
        log.warning(
            "implementation probed",
            extra={"implementation": to_checksum_address(implementation), "verdict": verdict, "gate_status": new_status,
                   "missing_selectors": len(report.missing_selectors), "missing_topics": len(report.missing_topics)},
        )
        return new_status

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
                log.warning("gate reopened", extra={"implementation": addr_str(gate["implementation"]),
                                                    "upgrade_block": gate["upgrade_block"]})
                return True
        return False

    async def current(self) -> dict[str, Any] | None:
        async with self.engine.connect() as conn:
            return await repo.get_gate(conn)
