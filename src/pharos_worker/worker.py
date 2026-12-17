from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from eth_utils import to_checksum_address
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from pharos_chain.discovery import DiscoveryResult
from pharos_chain.events import DecodedLog, decode_log
from pharos_chain.reader import BlockHeader, ChainReader
from pharos_chain.results import Ok, Unavailable
from pharos_chain.state import read_global, read_pools, read_positions
from pharos_common.metrics import Metrics, record_rpc
from pharos_common.settings import Settings
from pharos_store import models as m
from pharos_store import repo
from pharos_store.rows import addr_bytes, addr_str, global_row, pool_row, position_row, ts

from .alerts import evaluate_changes, monitor_point, observe_withdrawals
from .digest import EpochDigests, discover_for_digest, pending_boundaries
from .gate import GateController
from .operator import Conditions, OperatorMonitor, gate_closed_lines, notify_admins
from .rediscovery import queue_rediscovery, rediscover_wallet
from .retention import RetentionResult, run_retention

log = logging.getLogger(__name__)

BASELINE_STATEMENT = (
    "Current-state-first baseline (Decision 4): state was read at this block and events are indexed only from "
    "the following block. No history before this block is indexed; the lookback only located the last epoch boundary."
)
POSITION_EVENTS = {
    "StakeDelegated", "StakeUndelegated", "RewardClaimed", "RewardsCompounded", "RewardsCompoundedByOperator",
    "DelegatorWithdrawClaimed", "WithdrawalQueuedV5", "WithdrawalClaimedV5", "StakeCancelled",
}
POOL_EVENTS = {
    "DomainUpdate", "ValidatorRegistered", "ValidatorUpdated", "ValidatorExitRequested", "CommissionRateChangeRequested",
    "CommissionRateChanged", "DelegationEnabledChanged", "OwnerNominated", "OwnershipTransferred",
}
MAX_WINDOWS_PER_TICK = 30
# While the gate is closed on a rejected implementation, how often to check whether the proxy was upgraded again.
REJECTED_WATCH_INTERVAL_S = 60.0


class IntegrityHalt(Exception):
    pass


class CrashPoint(Exception):
    """Raised by test hooks to simulate a crash at a transaction boundary."""


def position_key(address: bytes, pool_id: bytes) -> bytes:
    return address + pool_id


@dataclass
class WindowResult:
    progressed: bool
    gate_closed: bool = False
    cursor: int | None = None


@dataclass
class WorkerState:
    last_pool_sweep: float = 0.0
    last_position_sweep: float = 0.0
    last_eval: float | None = None
    rescanned_epochs: set[int] = field(default_factory=set)
    head: int | None = None
    head_time: datetime | None = None
    finalized: int | None = None
    rpc_ok_at: datetime | None = None
    rpc_down_since: float | None = None
    last_retention: float | None = None
    last_rejected_watch: float | None = None
    last_error: str | None = None


class Worker:
    def __init__(
        self,
        engine: AsyncEngine,
        reader: ChainReader,
        settings: Settings,
        clock: Callable[[], float] = time.monotonic,
        crash_hook: Callable[[str], None] | None = None,
        metrics: Metrics | None = None,
    ) -> None:
        self.engine = engine
        self.reader = reader
        self.settings = settings
        self.gate = GateController(engine, reader, settings)
        self.gate.crash = self._crash
        self.clock = clock
        self.state = WorkerState()
        self.crash_hook = crash_hook or (lambda point: None)
        self.metrics = metrics
        self.digests = EpochDigests(engine, reader, settings.digest_max_wait_s, self._discover_digest_wallet,
                                    settings.max_alert_age_s)
        self.operator = OperatorMonitor(engine, settings, self._crash)

    # ------------------------------------------------------------ helpers

    def _crash(self, point: str) -> None:
        self.crash_hook(point)

    async def _impl(self) -> tuple[str | None, bool]:
        gate = await self.gate.current()
        if gate is None:
            return None, False
        return addr_str(gate["implementation"]), bool(gate["is_open"]) and not gate["halted"]

    async def _pinned(self) -> BlockHeader | None:
        latest, finalized = await self.reader.heads()
        if isinstance(latest, Ok):
            self.state.head = latest.value.number
            self.state.head_time = ts(latest.value.timestamp)
        if isinstance(finalized, Ok):
            self.state.finalized = finalized.value.number
        if not (isinstance(latest, Ok) and isinstance(finalized, Ok)):
            self.state.last_error = f"heads unavailable: {getattr(latest, 'kind', '')} {getattr(finalized, 'kind', '')}"
            return None
        target = min(latest.value.number, finalized.value.number) - self.reader.lag
        hdr = await self.reader.header(target)
        if not isinstance(hdr, Ok):
            self.state.last_error = f"pinned header unavailable: {getattr(hdr, 'kind', '')}"
            return None
        self.state.rpc_ok_at = datetime.now(UTC)
        return hdr.value

    # ------------------------------------------------------------ baseline

    async def ensure_baseline(self, pinned: BlockHeader) -> bool:
        async with self.engine.connect() as conn:
            if await repo.get_baseline(conn) is not None:
                return True
        b0 = pinned.number
        probe = await self.reader.read_many([], b0)
        if not probe.implementation:
            return False
        impl = probe.implementation
        status = await self.gate.evaluate(impl, b0)
        if status != "approved":
            async with self.engine.begin() as conn:
                await repo.set_gate(conn, addr_bytes(impl), False, f"implementation {status} at baseline")
                await notify_admins(conn, self.settings.admin_user_ids, "gate_closed", f"{impl.lower()}:baseline",
                                    "upgrade gate closed", gate_closed_lines(impl, None, None,
                                                                             f"implementation {status} at baseline"))
            log.error("baseline blocked: implementation not approved", extra={"implementation": impl, "gate_status": status})
            return False
        g, gb = await read_global(self.reader, b0, impl)
        if gb.impl_changed or any(isinstance(g.fields[k], Unavailable) for k in ("current_epoch", "all_validators", "paused")):
            log.warning("baseline global read incomplete; retrying later")
            return False
        if g.block != b0:
            return False
        pool_ids = list(g.fields["all_validators"].value)
        pools = await read_pools(self.reader, pool_ids, b0, impl)
        if pools.impl_changed or pools.block != b0:
            return False
        current_epoch = g.fields["current_epoch"].value
        found, lookback_from = await self._lookback(b0, current_epoch)
        if found is False:
            return False
        as_of = ts(pinned.timestamp)
        async with self.engine.begin() as conn:
            await repo.upsert_impl(conn, addr_bytes(impl), self.reader.bundle.sha256)
            await repo.set_gate(conn, addr_bytes(impl), True, None)
            await repo.register_pools(conn, pool_ids, "all_validators", b0)
            await self._write_pools(conn, pools.pools.values(), as_of)
            await repo.write_global_snapshot(conn, global_row(g, as_of, impl))
            if isinstance(found, DecodedLog):
                a = found.args
                await repo.upsert_epoch(conn, a["epochNumber"], found.block_number, ts(a["timestamp"]), a["totalStake"],
                                        list(a["activeValidators"]), "event")
                await repo.register_pools(conn, a["activeValidators"], "event", found.block_number)
                last_epoch = a["epochNumber"]
            else:
                await repo.upsert_epoch(conn, current_epoch, None, None, None, None, "baseline_read")
                last_epoch = None
            await repo.insert_baseline(
                conn,
                block_number=b0,
                block_hash=pinned.hash,
                block_timestamp=as_of,
                implementation=addr_bytes(impl),
                abi_sha256=self.reader.bundle.sha256,
                lookback_from=lookback_from,
                lookback_to=b0,
                last_epoch_found=last_epoch,
                statement=BASELINE_STATEMENT,
            )
            await repo.set_cursor(conn, b0, pinned.hash, as_of)
            incomplete = [p.pool_id for p in pools.pools.values() if any(isinstance(r, Unavailable) for r in p.fields.values())]
            await repo.mark_dirty(conn, "pool", incomplete, b0)
        log.info("baseline written", extra={"block": b0, "pools": len(pool_ids), "epoch": current_epoch,
                                            "lookback_found": isinstance(found, DecodedLog)})
        return True

    async def _lookback(self, b0: int, current_epoch: int) -> tuple[DecodedLog | None | bool, int | None]:
        topic = "0x" + self.reader.manifest.events["EpochChange"].topic0.hex()
        to = b0
        lowest = b0
        for _ in range(self.settings.lookback_max_windows):
            frm = max(0, to - self.settings.log_window_blocks + 1)
            res = await self.reader.get_logs(frm, to, [topic])
            if not isinstance(res, Ok):
                return False, None
            lowest = frm
            logs = [decode_log(self.reader.bundle, raw) for raw in res.value]
            epochs = [ev for ev in logs if ev.name == "EpochChange" and ev.args.get("epochNumber", -1) <= current_epoch]
            if epochs:
                return max(epochs, key=lambda e: e.key), lowest
            if frm == 0:
                break
            to = frm - 1
        return None, lowest

    # ------------------------------------------------------------ window processing

    async def process_window(self, pinned: BlockHeader) -> WindowResult:
        impl, is_open = await self._impl()
        if not is_open or impl is None:
            return WindowResult(False, gate_closed=True)
        async with self.engine.connect() as conn:
            cur = await repo.get_cursor(conn)
        if cur is None:
            return WindowResult(False)
        c = cur["last_block"]
        if pinned.number <= c:
            return WindowResult(False, cursor=c)
        frm, to = c + 1, min(c + self.settings.log_window_blocks, pinned.number)
        logs_res = await self.reader.get_logs(frm, to)
        if not isinstance(logs_res, Ok):
            self.state.last_error = f"eth_getLogs {frm}-{to}: {getattr(logs_res, 'kind', '?')}"
            return WindowResult(False, cursor=c)
        hdr = await self.reader.header(to)
        if not isinstance(hdr, Ok):
            self.state.last_error = f"header {to}: {getattr(hdr, 'kind', '?')}"
            return WindowResult(False, cursor=c)
        events = sorted((decode_log(self.reader.bundle, raw) for raw in logs_res.value), key=lambda e: e.key)
        proxy = self.reader.staking_proxy
        events = [e for e in events if e.address == proxy and frm <= e.block_number <= to]

        upgrade: DecodedLog | None = None
        new_impl: str | None = None
        start_impl = impl
        labels: dict[tuple[int, int], bytes] = {}
        for ev in events:
            if ev.name == "Upgraded":
                target = to_checksum_address(ev.args["implementation"])
                if target != impl:
                    status = await self.gate.status_of(target)
                    if status != "approved":
                        upgrade, new_impl = ev, target
                        break
                    impl = target
            labels[ev.key] = addr_bytes(impl)
        if upgrade is not None:
            events = [e for e in events if e.key < upgrade.key]
            cursor_block = upgrade.block_number - 1
            if cursor_block < frm - 1:
                cursor_block = frm - 1
            if cursor_block == to:
                cursor_hdr = hdr.value
            else:
                ch = await self.reader.header(cursor_block)
                if not isinstance(ch, Ok):
                    return WindowResult(False, cursor=c)
                cursor_hdr = ch.value
        else:
            cursor_hdr = hdr.value

        async with self.engine.begin() as conn:
            mismatched = await repo.insert_events(conn, events, lambda e: labels[e.key])
            if mismatched:
                raise IntegrityHalt(f"block hash mismatch for stored event at block {mismatched[0].block_number}")
            self._crash("window:after_insert")
            await self._apply_facts(conn, events)
            await repo.set_cursor(conn, cursor_hdr.number, cursor_hdr.hash, ts(cursor_hdr.timestamp))
            if upgrade is not None and new_impl is not None:
                await repo.upsert_impl(conn, addr_bytes(new_impl), self.reader.bundle.sha256, "probing",
                                       first_seen_block=upgrade.block_number, upgrade_tx=upgrade.tx_hash)
                await repo.set_gate(conn, addr_bytes(new_impl), False, "contract upgraded, verification pending",
                                    upgrade.block_number)
                await notify_admins(conn, self.settings.admin_user_ids, "gate_closed",
                                    f"{new_impl.lower()}:{upgrade.block_number}", "upgrade gate closed",
                                    gate_closed_lines(new_impl, upgrade.block_number, cursor_hdr.number,
                                                      "Upgraded event for an implementation that is not approved"))
            elif impl != start_impl:
                await repo.set_gate(conn, addr_bytes(impl), True, None)
            self._crash("window:before_commit")
        log.info("window committed", extra={"block_range": f"{frm}-{cursor_hdr.number}", "events": len(events),
                                            "implementation": impl})
        self._crash("window:after_commit")
        if upgrade is not None and new_impl is not None:
            log.error("contract upgrade detected; gate closed",
                      extra={"upgrade_block": upgrade.block_number, "implementation": new_impl})
            await self.gate.evaluate(new_impl, max(pinned.number, upgrade.block_number), upgrade.block_number, upgrade.tx_hash)
            await self.gate.try_reopen()
            return WindowResult(True, gate_closed=True, cursor=cursor_hdr.number)
        await self.reconcile_dirty()
        return WindowResult(True, cursor=cursor_hdr.number)

    async def _apply_facts(self, conn: AsyncConnection, events: list[DecodedLog]) -> None:
        tracked = set(await repo.tracked_wallets(conn))
        await queue_rediscovery(conn, self.reader.bundle, events, tracked)
        for ev in events:
            a, b = ev.args, ev.block_number
            name = ev.name
            if name == "EpochChange":
                active = list(a["activeValidators"])
                await repo.upsert_epoch(conn, a["epochNumber"], b, ts(a["timestamp"]), a["totalStake"], active, "event")
                await repo.register_pools(conn, active, "event", b)
                await repo.mark_dirty(conn, "pool", await repo.all_pool_ids(conn), b)
                await repo.mark_dirty(conn, "wallet", tracked, b)
                await repo.mark_dirty(conn, "global", [b"chain"], b)
            elif name == "ValidatorReward":
                await repo.register_pools(conn, [a["poolId"]], "event", b)
                await repo.insert_reward(conn, epoch_number=a["epochNumber"], pool_id=a["poolId"], owner=addr_bytes(a["owner"]),
                                         block_number=a["blockNumber"], base_reward=a["baseReward"],
                                         fee_reward=a["feeReward"], total_reward=a["totalReward"])
            elif name in POSITION_EVENTS:
                who = addr_bytes(a.get("delegator") or a.get("user"))
                pool_id = a["poolId"]
                await repo.register_pools(conn, [pool_id], "event", b)
                await repo.upsert_participants(conn, [(pool_id, who)], "event", b)
                await repo.mark_dirty(conn, "pool", [pool_id], b)
                await repo.mark_dirty(conn, "position", [position_key(who, pool_id)], b)
                if name == "WithdrawalQueuedV5":
                    await repo.record_queued_v5(conn, ev, pool_id, who, a["requestId"], {
                        "amount": a["amount"], "principal_amount": a["principalAmount"],
                        "reward_amount": a["rewardAmount"], "unlock_epoch": a["unlockEpoch"]})
                elif name == "WithdrawalClaimedV5":
                    await repo.record_claimed_v5(conn, pool_id, who, a["requestId"], b)
            elif name == "StakeClaimed":
                await repo.mark_dirty(conn, "wallet", [addr_bytes(a["user"])], b)
            elif name in POOL_EVENTS:
                await repo.register_pools(conn, [a["poolId"]], "event", b)
                await repo.mark_dirty(conn, "pool", [a["poolId"]], b)
            elif name in ("Paused", "Unpaused"):
                await repo.mark_dirty(conn, "global", [b"chain"], b)
            elif name in ("ErrorOccurred", "unknown"):
                log.warning("unexpected event stored", extra={"event": name, "block": b, "log_index": ev.log_index,
                                                             "detail": ev.error or ""})

    # ------------------------------------------------------------ reconciliation

    async def reconcile_dirty(self) -> bool:
        impl, is_open = await self._impl()
        if not is_open or impl is None:
            return False
        async with self.engine.connect() as conn:
            cur = await repo.get_cursor(conn)
            dirty = await repo.get_dirty(conn)
            tracked = set(await repo.tracked_wallets(conn))
        if cur is None or not any(dirty.values()):
            return True
        block, as_of = cur["last_block"], cur["block_timestamp"]

        if dirty["global"]:
            g, gb = await read_global(self.reader, block, impl)
            if gb.impl_changed:
                await self.handle_impl_change(gb.implementation, block)
                return False
            if not any(isinstance(r, Unavailable) for r in g.fields.values()) and g.block == block:
                async with self.engine.begin() as conn:
                    await repo.write_global_snapshot(conn, global_row(g, as_of, impl))
                    av = g.fields["all_validators"]
                    if isinstance(av, Ok):
                        await repo.register_pools(conn, av.value, "all_validators", block)
                    await repo.clear_dirty(conn, "global", dirty["global"])
                    self._crash("reconcile:global_before_commit")
                if isinstance(g.fields["current_epoch"], Ok):
                    await self.epoch_consistency_check(g.fields["current_epoch"].value, block)

        if dirty["pool"]:
            pools = await read_pools(self.reader, sorted(dirty["pool"]), block, impl)
            if pools.impl_changed:
                await self.handle_impl_change(pools.implementation, block)
                return False
            complete = [p for p in pools.pools.values()
                        if p.block == block and not any(isinstance(r, Unavailable) for r in p.fields.values())]
            async with self.engine.begin() as conn:
                await self._write_pools(conn, complete, as_of)
                await repo.clear_dirty(conn, "pool", [p.pool_id for p in complete])
                self._crash("reconcile:pools_before_commit")

        untracked_discovery = dirty["discovery"] - tracked
        if untracked_discovery:
            async with self.engine.begin() as conn:
                await repo.clear_dirty(conn, "discovery", untracked_discovery)
        for address in sorted(dirty["discovery"] & tracked):
            result = await rediscover_wallet(self.engine, self.reader, address, block, as_of, impl,
                                             before_commit=lambda: self._crash("rediscovery:before_commit"))
            if result.impl_changed:
                await self.handle_impl_change(result.implementation, block)
                return False
            dirty["wallet"].add(address)

        wallets: dict[bytes, set[bytes]] = {}
        for w in dirty["wallet"]:
            wallets.setdefault(w, set())
        for key in dirty["position"]:
            wallets.setdefault(key[:20], set()).add(key[20:])
        untracked = [w for w in wallets if w not in tracked]
        if untracked:
            async with self.engine.begin() as conn:
                await repo.clear_dirty(conn, "wallet", [w for w in dirty["wallet"] if w not in tracked])
                await repo.clear_dirty(conn, "position", [k for k in dirty["position"] if k[:20] not in tracked])
        for w in sorted(w for w in wallets if w in tracked):
            ok = await self._reconcile_wallet(w, wallets[w], block, as_of, impl, dirty)
            if ok is None:
                return False
        return True

    async def _write_pools(self, conn: AsyncConnection, pools: Any, as_of: datetime) -> None:
        for p in pools:
            row = pool_row(p, as_of)
            await repo.write_pool_snapshot(conn, row)
            if row["availability"].get("derived_status") == "ok":
                await repo.set_pool_exists(conn, p.pool_id, row["derived_status"] != "not_found")
            dl = p.fields.get("delegators")
            if isinstance(dl, Ok):
                await repo.set_pool_listing(conn, p.pool_id, [addr_bytes(a) for a in dl.value], p.block)

    async def _reconcile_wallet(self, wallet: bytes, extra_pools: set[bytes], block: int, as_of: datetime, impl: str,
                                dirty: dict[str, set[bytes]]) -> bool | None:
        async with self.engine.connect() as conn:
            known = await repo.wallet_pools(conn, wallet)
        pools: set[bytes] = set(extra_pools)
        for s in known.values():
            pools |= s
        if not pools:
            async with self.engine.begin() as conn:
                await repo.clear_dirty(conn, "wallet", [wallet])
            return True
        address = to_checksum_address(wallet)
        wr = await read_positions(self.reader, address, sorted(pools), block, impl, known["owner"])
        if isinstance(wr.legacy_all, Ok) and not wr.impl_changed:
            extra = {e.pool_id for e in wr.legacy_all.value if not e.processed} - pools
            if extra:
                pools |= extra
                wr = await read_positions(self.reader, address, sorted(pools), block, impl, known["owner"])
        if wr.impl_changed:
            await self.handle_impl_change(wr.implementation, block)
            return None
        complete = [p for p in wr.positions.values() if p.all_ok and p.block == block]
        async with self.engine.begin() as conn:
            if wr.legacy_all.ok:
                await repo.register_pools(conn, [e.pool_id for e in wr.legacy_all.value if not e.processed], "withdrawal", block)
            if known["manual"]:
                await repo.register_pools(conn, known["manual"], "manual", block)
            for pos in complete:
                # Replay-safe: a rolled-back first write leaves no snapshot, so the retry is a baseline too.
                baseline = not await repo.has_position_snapshot(conn, wallet, pos.pool_id)
                if await repo.write_position_snapshot(conn, position_row(pos, as_of)) is None:
                    continue
                v5 = {
                    r.request_id: {"amount": r.result.value.amount, "principal_amount": r.result.value.principal_amount,
                                   "reward_amount": r.result.value.reward_amount, "unlock_epoch": r.result.value.unlock_epoch}
                    for r in pos.v5_requests if r.result.value.exists
                }
                await observe_withdrawals(conn, pos, wallet, "v5", v5, baseline=baseline, block_time=as_of)
                legacy = {
                    e.index: {"amount": e.amount, "principal_amount": e.principal_amount, "reward_amount": e.reward_amount,
                              "unlock_epoch": e.unlock_epoch}
                    for e in pos.legacy.value
                }
                await observe_withdrawals(conn, pos, wallet, "legacy", legacy, baseline=baseline, block_time=as_of)
            if len(complete) == len(wr.positions):
                await repo.clear_dirty(conn, "wallet", [wallet])
                await repo.clear_dirty(conn, "position", [k for k in dirty["position"] if k[:20] == wallet])
            else:
                await repo.clear_dirty(conn, "position", [position_key(wallet, p.pool_id) for p in complete])
                await repo.mark_dirty(conn, "wallet", [wallet], block)
            self._crash("reconcile:wallet_before_commit")
        return True

    async def epoch_consistency_check(self, current_epoch: int, block: int) -> None:
        async with self.engine.connect() as conn:
            latest = await repo.latest_epoch(conn)
            last_event = await repo.latest_event_epoch(conn)
            baseline = await repo.get_baseline(conn)
        if latest is not None and current_epoch <= latest["epoch_number"]:
            return
        if current_epoch in self.state.rescanned_epochs or baseline is None:
            return
        self.state.rescanned_epochs.add(current_epoch)
        start = (last_event["boundary_block"] + 1) if last_event and last_event["boundary_block"] else baseline["block_number"] + 1
        start = max(start, baseline["block_number"] + 1)
        async with self.engine.connect() as conn:
            if await repo.rejected_since(conn, start) is not None:
                # Never ingest events from a period in which a rejected implementation was live: the gate moved
                # past it at its own upgrade block, so the re-scan starts there.
                gate = await repo.get_gate(conn)
                start = max(start, gate["upgrade_block"] if gate and gate["upgrade_block"] is not None else block + 1)
        log.warning("epoch ahead of stored epochs; re-scanning", extra={"current_epoch": current_epoch, "from": start, "to": block})
        impl, _ = await self._impl()
        frm = start
        while frm <= block:
            to = min(frm + self.settings.log_window_blocks - 1, block)
            res = await self.reader.get_logs(frm, to)
            if not isinstance(res, Ok):
                self.state.rescanned_epochs.discard(current_epoch)
                return
            events = sorted((decode_log(self.reader.bundle, raw) for raw in res.value), key=lambda e: e.key)
            events = [e for e in events if e.name != "Upgraded"]
            async with self.engine.begin() as conn:
                label = addr_bytes(impl or "0x" + "00" * 20)
                mismatched = await repo.insert_events(conn, events, lambda e: label)
                if mismatched:
                    raise IntegrityHalt("block hash mismatch during epoch re-scan")
                await self._apply_facts(conn, events)
            frm = to + 1

    async def handle_impl_change(self, observed: str | None, block: int, after_rejection: bool = False) -> None:
        """Implementation changed without a processed Upgraded log: find the change block, rewind and close the gate.

        With `after_rejection` the gate is closed on a rejected implementation and the proxy moved away from it.
        The cursor then moves forward to just before the change, so nothing from the rejected implementation's
        period is ingested, and the global state, every pool and every tracked wallet are marked for re-reading.
        """
        impl, _ = await self._impl()
        if observed is None or impl is None:
            return
        lo, hi = None, block
        step = self.settings.log_window_blocks
        probe = block - step
        while probe > 0:
            b = await self.reader.read_many([], probe)
            if b.implementation is None:
                return
            if b.implementation == impl:
                lo = probe
                break
            hi = probe
            step *= 2
            probe = block - step
        if lo is None:
            return
        while hi - lo > 1:
            mid = (lo + hi) // 2
            b = await self.reader.read_many([], mid)
            if b.implementation is None:
                return
            if b.implementation == impl:
                lo = mid
            else:
                hi = mid
        upgrade_block = hi
        hdr = await self.reader.header(upgrade_block - 1)
        if not isinstance(hdr, Ok):
            return
        if after_rejection:
            reason = "implementation changed after a rejected implementation, verification pending"
            detail = (f"the proxy was upgraded away from the rejected implementation {impl}; events from its period "
                      f"are not ingested, and pools and wallets are re-read after approval")
            cursor_shown = None  # the snapshots are older than the cursor, which skips the rejected period
        else:
            reason = "implementation changed, verification pending"
            detail = "implementation changed in reads without a processed Upgraded event"
            cursor_shown = hdr.value.number
        async with self.engine.begin() as conn:
            await conn.execute(delete(m.chain_event).where(m.chain_event.c.block_number >= upgrade_block))
            await repo.set_cursor(conn, hdr.value.number, hdr.value.hash, ts(hdr.value.timestamp))
            await repo.upsert_impl(conn, addr_bytes(observed), self.reader.bundle.sha256, "probing", first_seen_block=upgrade_block)
            await repo.set_gate(conn, addr_bytes(observed), False, reason, upgrade_block)
            if after_rejection:
                await repo.mark_dirty(conn, "global", [b"chain"], hdr.value.number)
                await repo.mark_dirty(conn, "pool", await repo.all_pool_ids(conn), hdr.value.number)
                await repo.mark_dirty(conn, "wallet", await repo.tracked_wallets(conn), hdr.value.number)
            await notify_admins(conn, self.settings.admin_user_ids, "gate_closed", f"{observed.lower()}:{upgrade_block}",
                                "upgrade gate closed", gate_closed_lines(observed, upgrade_block, cursor_shown, detail))
            self._crash("gate:rejected_impl_change_before_commit" if after_rejection else "gate:impl_change_before_commit")
        log.error("implementation change detected in reads; gate closed",
                  extra={"upgrade_block": upgrade_block, "implementation": observed, "after_rejection": after_rejection})
        await self.gate.evaluate(observed, max(block, upgrade_block), upgrade_block)
        await self.gate.try_reopen()

    async def follow_rejected_implementation(self, block: int) -> None:
        """While the gate is closed on a rejected implementation, check every REJECTED_WATCH_INTERVAL_S whether the
        proxy was upgraded again; if so, move the gate to the new implementation. A failed read changes nothing."""
        now = self.clock()
        last = self.state.last_rejected_watch
        if last is not None and now - last < REJECTED_WATCH_INTERVAL_S:
            return
        async with self.engine.connect() as conn:
            gate = await repo.get_gate(conn)
            row = await repo.get_impl(conn, gate["implementation"]) if gate else None
        if gate is None or gate["is_open"] or gate["halted"] or row is None or row["gate_status"] != "rejected":
            return
        self.state.last_rejected_watch = now
        current = (await self.reader.read_many([], block)).implementation
        if current is None or addr_bytes(current) == gate["implementation"]:
            return
        log.warning("proxy upgraded away from a rejected implementation",
                    extra={"implementation": current, "rejected": addr_str(gate["implementation"])})
        await self.handle_impl_change(current, block, after_rejection=True)

    # ------------------------------------------------------------ periodic sweeps

    async def maybe_sweep(self) -> None:
        now = self.clock()
        async with self.engine.connect() as conn:
            cur = await repo.get_cursor(conn)
        if cur is None:
            return
        block = cur["last_block"]
        marked = False
        async with self.engine.begin() as conn:
            if now - self.state.last_pool_sweep >= self.settings.reconcile_pools_s:
                await repo.mark_dirty(conn, "pool", await repo.all_pool_ids(conn), block)
                await repo.mark_dirty(conn, "global", [b"chain"], block)
                self.state.last_pool_sweep = now
                marked = True
            if now - self.state.last_position_sweep >= self.settings.reconcile_positions_s:
                await repo.mark_dirty(conn, "wallet", await repo.tracked_wallets(conn), block)
                self.state.last_position_sweep = now
                marked = True
        if marked:
            await self.reconcile_dirty()

    # ------------------------------------------------------------ monitoring

    async def _discover_digest_wallet(
        self, wallet: bytes, block: int, impl: str, registry: set[bytes],
    ) -> DiscoveryResult:
        """A rediscovery hook may reuse a result only when it was read at this exact boundary."""
        return await discover_for_digest(self.engine, self.reader, wallet, block, impl, registry)

    async def maybe_monitor(self) -> None:
        now = self.clock()
        last_eval = self.state.last_eval
        due = last_eval is None or now - last_eval >= self.settings.eval_interval_s
        async with self.engine.connect() as conn:
            point = await monitor_point(conn)
            if point is None:
                return
            boundaries = await pending_boundaries(conn, point.block)
            if due:
                s = m.state_change
                due = (await conn.execute(select(s.c.id).where(~s.c.evaluated, s.c.to_block <= point.block)
                                          .limit(1))).scalar_one_or_none() is not None
        if not (due or boundaries) or not await point.is_unpaused(self.reader):
            return
        if due:
            async with self.engine.begin() as conn:
                if not await point.still_current(conn):
                    return
                evaluated = await evaluate_changes(conn, point.block, self.settings.alert_default_bps,
                                                   lambda: self._crash("alerts:before_commit"),
                                                   max_age_s=self.settings.max_alert_age_s, now=datetime.now(UTC))
            if evaluated:
                self.state.last_eval = now
        for boundary in boundaries:
            await self.digests.process(point, boundary, lambda: self._crash("digest:before_commit"))

    # ------------------------------------------------------------ integrity

    async def check_cursor_hash(self) -> None:
        async with self.engine.connect() as conn:
            cur = await repo.get_cursor(conn)
        if cur is None:
            return
        res = await self.reader.header(cur["last_block"])
        if isinstance(res, Ok) and res.value.hash != cur["block_hash"]:
            raise IntegrityHalt(f"cursor block {cur['last_block']} hash changed")

    # ------------------------------------------------------------ loop

    async def tick(self) -> str:
        """One iteration. Returns a short state label."""
        gate = await self.gate.current()
        if gate is not None and gate["halted"]:
            return "halted"
        await self.gate.apply_decisions()
        pinned = await self._pinned()
        if pinned is None:
            if self.state.rpc_down_since is None:
                self.state.rpc_down_since = self.clock()
            return "rpc_unavailable"
        self.state.rpc_down_since = None
        if not await self.ensure_baseline(pinned):
            return "baseline_pending"
        if not await self.gate.try_reopen():
            await self.gate.resume_probe(pinned.number)
            await self.follow_rejected_implementation(pinned.number)
            if not await self.gate.try_reopen():
                return "gate_closed"
        try:
            await self.check_cursor_hash()
            await self.reconcile_dirty()
            for _ in range(MAX_WINDOWS_PER_TICK):
                res = await self.process_window(pinned)
                if res.gate_closed:
                    return "gate_closed"
                if not res.progressed:
                    break
            await self.maybe_sweep()
            await self.maybe_monitor()
        except IntegrityHalt as exc:
            async with self.engine.begin() as conn:
                await repo.halt(conn, str(exc))
                await notify_admins(conn, self.settings.admin_user_ids, "halted",
                                    hashlib.sha256(str(exc).encode()).hexdigest()[:16], "worker halted", [
                                        f"Integrity incident: {exc}.",
                                        "Indexing is halted until an operator investigates; see the runbook.",
                                    ])
            log.critical("integrity incident; worker halted", extra={"detail": str(exc)})
            return "halted"
        return "ok"

    # ------------------------------------------------------------ operations

    async def maybe_retention(self, now: datetime | None = None) -> RetentionResult | None:
        last = self.state.last_retention
        if last is not None and self.clock() - last < self.settings.retention_interval_s:
            return None
        result = await run_retention(self.engine, self.settings, now=now, crash=self._crash)
        self.state.last_retention = self.clock()
        return result

    def _lag_s(self, cur: dict[str, Any] | None) -> float | None:
        """Indexing lag in chain time: head block time minus indexed block time."""
        if not cur or not cur["block_timestamp"] or not self.state.head_time:
            return None
        return max(0.0, (self.state.head_time - cur["block_timestamp"]).total_seconds())

    async def conditions(self) -> Conditions:
        async with self.engine.connect() as conn:
            cur = await repo.get_cursor(conn)
            gate = await repo.get_gate(conn)
        down = self.clock() - self.state.rpc_down_since if self.state.rpc_down_since is not None else None
        return Conditions(gate_open=bool(gate and gate["is_open"]), halted=bool(gate and gate["halted"]),
                          lag_s=self._lag_s(cur), rpc_down_s=down)

    async def check_operator(self) -> list[str]:
        return await self.operator.check(await self.conditions())

    async def heartbeat(self, label: str) -> None:
        async with self.engine.connect() as conn:
            cur = await repo.get_cursor(conn)
            gate = await repo.get_gate(conn)
            unknown = await repo.unknown_event_count(conn)
        details: dict[str, Any] = {
            "state": label,
            "cursor": cur["last_block"] if cur else None,
            "head": self.state.head,
            "finalized": self.state.finalized,
            "lag_blocks": (min(self.state.head, self.state.finalized) - cur["last_block"])
            if cur and self.state.head and self.state.finalized else None,
            "gate_open": bool(gate and gate["is_open"]),
            "gate_reason": gate["reason"] if gate else None,
            "halted": bool(gate and gate["halted"]),
            "breaker": self.reader.rpc.breaker_state,
            "rpc_endpoints": self.reader.rpc.endpoint_status(),
            "rpc_requests": self.reader.rpc.stats.requests,
            "rpc_rate_limited": self.reader.rpc.stats.rate_limited,
            "unknown_events": unknown,
            "rpc_ok_at": self.state.rpc_ok_at.isoformat() if self.state.rpc_ok_at else None,
        }
        ok = label in ("ok", "gate_closed", "baseline_pending")
        async with self.engine.begin() as conn:
            await repo.heartbeat(conn, "worker", ok, None if ok else (self.state.last_error or label), details)
        if self.metrics is not None:
            await self._record_metrics(details, cur)

    async def _record_metrics(self, details: dict[str, Any], cur: dict[str, Any] | None) -> None:
        mt = self.metrics
        assert mt is not None
        q = m.notification_outbox.c
        async with self.engine.connect() as conn:
            by_status = dict((await conn.execute(select(q.status, func.count()).group_by(q.status))).tuples().all())
        mt.set("pharos_indexed_block", details["cursor"], "Last indexed block (log cursor)")
        mt.set("pharos_chain_head_block", details["head"], "Latest chain head seen by the worker")
        mt.set("pharos_finalized_block", details["finalized"], "Latest finalized block seen by the worker")
        mt.set("pharos_indexing_lag_blocks", details["lag_blocks"], "min(head, finalized) minus the indexed block")
        mt.set("pharos_indexing_lag_seconds", self._lag_s(cur), "Head block time minus indexed block time")
        mt.set("pharos_gate_open", details["gate_open"], "1 if the upgrade gate is open")
        mt.set("pharos_worker_halted", details["halted"], "1 if the worker halted on an integrity incident")
        mt.set("pharos_unknown_events", details["unknown_events"], "Stored events with unknown topics")
        record_rpc(mt, details["rpc_endpoints"])
        mt.clear("pharos_outbox_rows")
        for status in ("pending", "retry", "sending", "sent", "dead", "suppressed", "uncertain"):
            mt.set("pharos_outbox_rows", by_status.get(status, 0),
                   "Outbox rows by status (queue depth: pending, retry, sending; sent and dead within retention)",
                   {"status": status})

    async def run_forever(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            label = "error"
            try:
                label = await self.tick()
            except Exception:
                log.exception("worker tick failed")
            try:
                await self.heartbeat(label)
            except Exception:
                log.exception("heartbeat failed")
            for job in (self.check_operator, self.maybe_retention):
                try:
                    await job()
                except Exception:
                    log.exception("periodic job failed", extra={"job": job.__name__})
            try:
                await asyncio.wait_for(stop.wait(), timeout=self.settings.poll_interval_s)
            except TimeoutError:
                pass

