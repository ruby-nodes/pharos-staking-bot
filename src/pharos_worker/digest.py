"""Prepare epoch digests from exact boundary reads, never from rolling snapshots."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from pharos_bot.render import UNAVAILABLE, fmt_rate, fmt_time, fmt_wei, short_hex
from pharos_chain.discovery import DiscoveryResult, SourceOutcome, discover
from pharos_chain.reader import ChainReader
from pharos_chain.results import Ok, Result
from pharos_chain.state import PoolRead, PositionRead, legacy_claimable, read_global, read_pools, v5_claimable
from pharos_store import models as m, repo
from pharos_store.rows import addr_bytes, addr_str, json_value

from .alerts import MonitorPoint, Subscription, enqueue, enqueue_delayed_summary, subscriptions

DiscoverAtBoundary = Callable[[bytes, int, str, set[bytes]], Awaitable[DiscoveryResult]]


@dataclass(frozen=True)
class Boundary:
    epoch: int
    block: int
    time: datetime | None
    recorded_at: datetime


@dataclass
class Watches:
    pools: list[bytes] = field(default_factory=list)
    wallets: list[bytes] = field(default_factory=list)


@dataclass(frozen=True)
class ValidatorValues:
    status: str | None = None
    stake: int | None = None
    commission: int | None = None
    pending_rate: int | None = None
    pending_epoch: int | None = None


@dataclass(frozen=True)
class WalletValues:
    effective_stake: int | None = None
    unclaimed_rewards: int | None = None
    claimable_withdrawals: int | None = None


@dataclass
class DigestValues:
    next_boundary: datetime | None = None
    commission_scale: int | None = None
    pools: dict[bytes, ValidatorValues] = field(default_factory=dict)
    wallets: dict[bytes, WalletValues] = field(default_factory=dict)

    def incomplete(self) -> bool:
        return (
            self.next_boundary is None or (bool(self.pools) and not self.commission_scale)
            or any(None in (p.status, p.stake, p.commission, p.pending_epoch)
                   or (p.pending_epoch != 0 and p.pending_rate is None) for p in self.pools.values())
            or any(None in (w.effective_stake, w.unclaimed_rewards, w.claimable_withdrawals)
                   for w in self.wallets.values())
        )


async def pending_boundaries(conn: AsyncConnection, block: int) -> list[Boundary]:
    e, d = m.epoch, m.epoch_digest
    rows = await conn.execute(
        select(e.c.epoch_number, e.c.boundary_block, e.c.boundary_timestamp, e.c.recorded_at)
        .outerjoin(d, d.c.epoch_number == e.c.epoch_number)
        .where(
            e.c.source == "event", e.c.boundary_block > select(m.baseline.c.block_number).scalar_subquery(),
            e.c.boundary_block <= block, d.c.epoch_number.is_(None),
        ).order_by(e.c.boundary_block, e.c.epoch_number).limit(10)
    )
    return [Boundary(*row) for row in rows]


async def _audience(conn: AsyncConnection, boundary: Boundary) -> dict[int, Watches]:
    subs = await subscriptions(conn)
    users: dict[int, Watches] = {}
    for watch, key, attr in (
        (m.watch_validator, m.watch_validator.c.pool_id, "pools"),
        (m.watch_wallet, m.watch_wallet.c.address, "wallets"),
    ):
        for user, scope_id in await conn.execute(
            select(watch.c.user_id, key).join(m.tg_user, watch.c.user_id == m.tg_user.c.user_id)
            .where(m.tg_user.c.blocked_at.is_(None), watch.c.created_at <= boundary.recorded_at)
            .order_by(watch.c.user_id, key)
        ):
            if subs.get((user, "user", b"", "epoch_close"), Subscription()).enabled:
                getattr(users.setdefault(user, Watches()), attr).append(scope_id)
    return users


def _at(result: Result, block: int) -> Any:
    return result.value if isinstance(result, Ok) and result.block == block else None


def _validator(p: PoolRead, block: int) -> ValidatorValues:
    validator = _at(p.fields["validator"], block)
    pending = _at(p.fields["pending_commission"], block)
    return ValidatorValues(
        _at(p.status, block), validator.total_stake if validator is not None else None,
        _at(p.fields["commission_rate"], block), pending.new_rate if pending is not None else None,
        pending.effective_epoch if pending is not None else None,
    )


def _claimable(position: PositionRead, block: int) -> int | None:
    epoch = _at(position.current_epoch, block)
    ids = _at(position.v5_ids, block)
    legacy = _at(position.legacy, block)
    if epoch is None or ids is None or legacy is None or set(ids) != {r.request_id for r in position.v5_requests}:
        return None
    v5 = [_at(r.result, block) for r in position.v5_requests]
    if any(r is None for r in v5):
        return None
    return sum(r.amount for r in v5 if v5_claimable(r, epoch)) + sum(
        r.amount for r in legacy if legacy_claimable(r, epoch)
    )


def _total(values: list[int | None]) -> int | None:
    return None if any(v is None for v in values) else sum(v for v in values if v is not None)


def _wallet(discovery: DiscoveryResult, block: int) -> WalletValues:
    if discovery.block != block or not discovery.all_ok or discovery.impl_changed:
        return WalletValues()
    if not discovery.candidates:
        return WalletValues(0, 0, 0)
    read = discovery.wallet
    if read is None or read.block != block or read.impl_changed or set(discovery.candidates) != read.positions.keys():
        return WalletValues()
    positions = list(read.positions.values())
    return WalletValues(
        _total([_at(p.effective_stake, block) for p in positions]),
        _total([_at(p.reward, block) for p in positions]),
        _total([_claimable(p, block) for p in positions]),
    )


def _render(boundary: Boundary, values: DigestValues, watch: Watches) -> list[str]:
    lines = [
        f"Boundary: {fmt_time(boundary.time)} (block {boundary.block:,})",
        f"Estimated next boundary: {fmt_time(values.next_boundary)}",
    ]
    for pid in watch.pools:
        p = values.pools[pid]
        pending = fmt_rate(p.pending_rate, values.commission_scale)
        if p.pending_epoch == 0:
            pending = "none"
        elif p.pending_epoch is None:
            pending = UNAVAILABLE
        elif pending != UNAVAILABLE:
            pending += f" from epoch {p.pending_epoch}"
        lines.append(
            f"Validator {short_hex(pid)}: {p.status or UNAVAILABLE}; stake {fmt_wei(p.stake, max_frac=18)}; "
            f"commission {fmt_rate(p.commission, values.commission_scale)}; pending commission {pending}"
        )
    for address in watch.wallets:
        w = values.wallets[address]
        lines.append(
            f"Wallet {short_hex(address)}: effective stake {fmt_wei(w.effective_stake, max_frac=18)}; "
            f"unclaimed rewards {fmt_wei(w.unclaimed_rewards, max_frac=18)}; "
            f"claimable withdrawals {fmt_wei(w.claimable_withdrawals, max_frac=18)}"
        )
    return lines


class EpochDigests:
    def __init__(
        self, engine: AsyncEngine, reader: ChainReader, max_wait_s: float, discover_wallet: DiscoverAtBoundary,
        max_alert_age_s: float | None = None,
    ) -> None:
        self.engine = engine
        self.reader = reader
        self.max_wait_s = max_wait_s
        self.discover_wallet = discover_wallet
        self.max_alert_age_s = max_alert_age_s

    def _too_old(self, boundary: Boundary) -> bool:
        return (self.max_alert_age_s is not None and boundary.time is not None
                and (datetime.now(UTC) - boundary.time).total_seconds() > self.max_alert_age_s)

    async def process(self, point: MonitorPoint, boundary: Boundary, before_commit: Callable[[], None]) -> None:
        async with self.engine.connect() as conn:
            users = await _audience(conn, boundary)
        too_old = self._too_old(boundary)
        values = await self._read(boundary, users) if users and not too_old else DigestValues()
        expired = (datetime.now(UTC) - boundary.recorded_at).total_seconds() >= self.max_wait_s
        if users and values.incomplete() and not expired and not too_old:
            return
        d = m.epoch_digest
        async with self.engine.begin() as conn:
            e = m.epoch
            stored = (await conn.execute(select(e.c.boundary_block, e.c.boundary_timestamp).where(
                e.c.epoch_number == boundary.epoch, e.c.source == "event",
            ).with_for_update())).one_or_none()
            if stored != (boundary.block, boundary.time) or not await point.still_current(conn):
                return
            if users != await _audience(conn, boundary):
                return
            if too_old:
                # Decision 4: a digest for a boundary older than MAX_ALERT_AGE_S is not sent.
                assert self.max_alert_age_s is not None
                for user in users:
                    await enqueue_delayed_summary(conn, user, f"dl:{user}:e{boundary.epoch}",
                                                  {"epoch": boundary.epoch}, self.max_alert_age_s)
                await conn.execute(insert(d).values(
                    epoch_number=boundary.epoch, boundary_block=boundary.block, status="skipped", recipients=0,
                    detail="older than MAX_ALERT_AGE_S; delayed-changes notice instead" if users else "no eligible watchers",
                ).on_conflict_do_nothing(index_elements=["epoch_number"]))
                before_commit()
                return
            for user, watch in users.items():
                payload = {
                    "epoch": boundary.epoch, "boundary_block": boundary.block,
                    "boundary_time": json_value(boundary.time), "estimated_next_boundary": json_value(values.next_boundary),
                    "commission_scale": json_value(values.commission_scale),
                    "validators": {"0x" + p.hex(): json_value(vars(values.pools[p])) for p in watch.pools},
                    "wallets": {"0x" + w.hex(): json_value(vars(values.wallets[w])) for w in watch.wallets},
                }
                await enqueue(conn, user, f"ec:{user}:{boundary.epoch}", "epoch_close", payload,
                              f"Epoch {boundary.epoch} close", _render(boundary, values, watch))
            await conn.execute(insert(d).values(
                epoch_number=boundary.epoch, boundary_block=boundary.block, status="emitted" if users else "skipped",
                recipients=len(users), detail=("boundary data unavailable in part" if values.incomplete() else None)
                if users else "no eligible watchers",
            ).on_conflict_do_nothing(index_elements=["epoch_number"]))
            before_commit()

    async def _read(self, boundary: Boundary, users: Mapping[int, Watches]) -> DigestValues:
        pools = sorted({p for watch in users.values() for p in watch.pools})
        wallets = sorted({w for watch in users.values() for w in watch.wallets})
        values = DigestValues(pools=dict.fromkeys(pools, ValidatorValues()), wallets=dict.fromkeys(wallets, WalletValues()))
        block = boundary.block
        probe = await self.reader.read_many([], block)
        if probe.block != block or probe.implementation is None:
            return values
        impl = probe.implementation
        async with self.engine.connect() as conn:
            approval = await repo.get_impl(conn, addr_bytes(impl))
            registry = set((await conn.execute(select(m.pool.c.pool_id).where(
                m.pool.c.first_seen_block <= block,
            ))).scalars())
        if not approval or approval["gate_status"] != "approved":
            return values
        g, batch = await read_global(self.reader, block, impl)
        if batch.impl_changed or g.block != block:
            return values
        duration = _at(g.fields["epoch_duration_ms"], block)
        if boundary.time is not None and duration:
            try:
                values.next_boundary = boundary.time + timedelta(milliseconds=duration)
            except OverflowError:
                pass
        values.commission_scale = _at(g.fields["commission_scale"], block)
        registry.update(_at(g.fields["all_validators"], block) or ())
        if pools:
            read = await read_pools(self.reader, pools, block, impl)
            if not read.impl_changed and read.block == block:
                values.pools.update({p: _validator(v, block) for p, v in read.pools.items()})
        for wallet in wallets:
            values.wallets[wallet] = _wallet(await self.discover_wallet(wallet, block, impl, registry), block)
        return values


async def discover_for_digest(
    engine: AsyncEngine, reader: ChainReader, wallet: bytes, block: int, impl: str, registry: set[bytes],
) -> DiscoveryResult:
    """Read-only discovery, including pools already linked by the regular worker pass."""
    async with engine.connect() as conn:
        known = await repo.wallet_pools(conn, wallet)
    indexed = SourceOutcome("ok", known["participant"] | known["link_worker"] | known["link_bot"] | known["owner"])
    address = addr_str(wallet)
    assert address is not None
    return await discover(reader, address, block, impl, sorted(registry), indexed, known["manual"], known["owner"])
