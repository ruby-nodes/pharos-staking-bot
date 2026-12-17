"""Bot-side data access and rate-limited on-demand chain reads. The bot never writes chain snapshots."""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from eth_utils import is_checksum_address, to_checksum_address
from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from pharos_chain.discovery import DiscoveryResult, SourceOutcome, discover
from pharos_chain.reader import BlockHeader, ChainReader
from pharos_chain.results import Ok, Result, Unavailable
from pharos_chain.state import PoolRead, WalletRead, effective_stake, read_pools, read_positions
from pharos_common.logs import hash_user_id
from pharos_common.metrics import Metrics, record_rpc
from pharos_common.settings import Settings
from pharos_store import models as m
from pharos_store import repo
from pharos_store.rows import addr_str, pool_row, ts

from .render import WEI
from .views import ChainContext

ADDRESS_RE = re.compile(r"^(0x)?[0-9a-fA-F]{40}$")
IMPL_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
POOL_RE = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
LABEL_RE = re.compile(r"^[\w .\-]{1,32}$")
ALERT_TYPES = {
    "user": ("epoch_close",),
    "pool": ("validator_status", "validator_stake"),
    "wallet": ("position_change",),
}
THRESHOLD_ALERTS = ("validator_stake", "position_change")


class UserError(Exception):
    """A user-facing validation error; the message is plain text."""


def parse_address(text: str) -> bytes:
    text = text.strip()
    if not ADDRESS_RE.match(text):
        raise UserError("An address must be 40 hexadecimal characters (optionally prefixed with 0x).")
    return bytes.fromhex(text[2:] if text.lower().startswith("0x") else text)


def parse_pool_id(text: str) -> bytes:
    text = text.strip()
    if not POOL_RE.match(text):
        raise UserError("A pool ID must be 64 hexadecimal characters (optionally prefixed with 0x).")
    return bytes.fromhex(text[2:] if text.lower().startswith("0x") else text)


def parse_impl_address(text: str) -> bytes:
    """Admin input: a 0x-prefixed address. Mixed case must be a valid EIP-55 checksum."""
    text = text.strip()
    if not IMPL_ADDRESS_RE.match(text):
        raise UserError("An implementation address must be 0x followed by 40 hexadecimal characters.")
    body = text[2:]
    if body not in (body.lower(), body.upper()) and not is_checksum_address(text):
        raise UserError("The address checksum (EIP-55 letter case) does not match. Paste it exactly, or in lower case.")
    return bytes.fromhex(body)


def parse_label(text: str | None) -> str | None:
    if text is None or not text.strip():
        return None
    text = text.strip()
    if not LABEL_RE.match(text):
        raise UserError("Labels may contain up to 32 letters, digits, spaces, dots, dashes or underscores.")
    return text


def parse_alert_threshold(text: str) -> tuple[int | None, int | None]:
    text = text.strip().lower()
    bps = re.fullmatch(r"([0-9]{1,10}) *bps", text)
    if bps and int(bps[1]) <= 2**31 - 1:
        return None, int(bps[1])
    amount = re.fullmatch(r"([0-9]{1,60})(?:\.([0-9]{1,18}))? *pros", text)
    if amount:
        return int(amount[1]) * WEI + int((amount[2] or "").ljust(18, "0")), None
    raise UserError("Reply with a nonnegative amount like 12.5 PROS (up to 18 decimal places), or an integer like 100 bps.")


class Cooldown:
    def __init__(self, seconds: float, clock: Any = time.monotonic) -> None:
        self.seconds = seconds
        self.clock = clock
        self._last: dict[Any, float] = {}

    def remaining(self, key: Any) -> float:
        last = self._last.get(key)
        if last is None:
            return 0.0
        return max(0.0, self.seconds - (self.clock() - last))

    def hit(self, key: Any) -> None:
        self._last[key] = self.clock()


@dataclass(frozen=True)
class AdminStatus:
    backlog: int
    oldest: datetime | None
    pending: list[dict[str, Any]]
    decisions: list[dict[str, Any]]


@dataclass(frozen=True)
class DelegatorList:
    pool_id: bytes
    header: BlockHeader
    implementation: str
    addresses: tuple[str, ...]


class BotService:
    def __init__(self, engine: AsyncEngine, reader: ChainReader, settings: Settings, clock: Any = time.monotonic) -> None:
        self.engine = engine
        self.reader = reader
        self.settings = settings
        self.discovery_cooldown = Cooldown(settings.discovery_cooldown_s, clock)
        self.refresh_cooldown = Cooldown(settings.refresh_cooldown_s, clock)
        self.stale_after_s = max(120.0, 4 * settings.poll_interval_s)
        self.metrics: Metrics | None = None

    # ------------------------------------------------------------ context

    async def context(self) -> ChainContext:
        async with self.engine.connect() as conn:
            gate = await repo.get_gate(conn)
            g = (await conn.execute(select(m.global_snapshot))).mappings().first()
            hb = (await conn.execute(select(m.component_heartbeat).where(m.component_heartbeat.c.component == "worker"))).mappings().first()
        ctx = ChainContext()
        if gate:
            ctx.gate_open = bool(gate["is_open"]) and not gate["halted"]
            ctx.gate_reason = gate["reason"]
            ctx.upgrade_block = gate["upgrade_block"] if not gate["is_open"] else None
            ctx.halted = bool(gate["halted"])
        if g:
            gd = dict(g)
            ctx.global_row = gd
            av = gd["availability"]
            ctx.paused = gd["paused"] if av.get("paused") == "ok" else None
            ctx.commission_scale = int(gd["commission_scale"]) if av.get("commission_scale") == "ok" else None
            ctx.current_epoch = gd["current_epoch"] if av.get("current_epoch") == "ok" else None
            ctx.epoch_duration_ms = gd["epoch_duration_ms"] if av.get("epoch_duration_ms") == "ok" else None
        if hb:
            ctx.worker = dict(hb)
            ok_at = (hb["details"] or {}).get("rpc_ok_at")
            if ok_at:
                age = (datetime.now(UTC) - datetime.fromisoformat(ok_at)).total_seconds()
                ctx.stale = age > self.stale_after_s
        return ctx

    async def expected_impl(self) -> str | None:
        async with self.engine.connect() as conn:
            gate = await repo.get_gate(conn)
        if not gate or not gate["is_open"] or gate["halted"]:
            return None
        return addr_str(gate["implementation"])

    async def gate_detail(self) -> str:
        async with self.engine.connect() as conn:
            gate = await repo.get_gate(conn)
        if gate is None:
            return "chain data not indexed yet"
        if gate["halted"]:
            return "indexing halted"
        return "contract upgrade verification pending"

    async def pinned(self) -> BlockHeader | Unavailable:
        res = await self.reader.pinned_block()
        return res.value if isinstance(res, Ok) else res  # type: ignore[return-value]

    # ------------------------------------------------------------ users

    async def ensure_user(self, user_id: int) -> None:
        async with self.engine.begin() as conn:
            await conn.execute(pg_insert(m.tg_user).values(user_id=user_id).on_conflict_do_nothing())

    @staticmethod
    async def _lock_user(conn: AsyncConnection, user_id: int) -> None:
        """Serialize a user's watchlist changes so concurrent commands cannot exceed the caps (decision 7)."""
        await conn.execute(pg_insert(m.tg_user).values(user_id=user_id).on_conflict_do_nothing())
        await conn.execute(select(m.tg_user.c.user_id).where(m.tg_user.c.user_id == user_id).with_for_update())

    async def set_blocked(self, user_id: int, blocked: bool) -> None:
        """Record whether a known user blocked the bot. Never creates a user; writes only on a state change."""
        u = m.tg_user.c
        stmt = update(m.tg_user).where(u.user_id == user_id)
        if blocked:
            stmt = stmt.where(u.blocked_at.is_(None)).values(blocked_at=func.now())
        else:
            stmt = stmt.where(u.blocked_at.is_not(None)).values(blocked_at=None)
        async with self.engine.begin() as conn:
            await conn.execute(stmt)

    async def delete_user(self, user_id: int) -> None:
        async with self.engine.begin() as conn:
            addrs = list((await conn.execute(select(m.watch_wallet.c.address).where(m.watch_wallet.c.user_id == user_id))).scalars())
            await conn.execute(delete(m.tg_user).where(m.tg_user.c.user_id == user_id))
            await self._forget_orphans(conn, addrs)

    async def _forget_orphans(self, conn: Any, addrs: list[bytes]) -> None:
        for a in addrs:
            still = (await conn.execute(select(func.count()).select_from(m.watch_wallet).where(m.watch_wallet.c.address == a))).scalar()
            if not still:
                await conn.execute(delete(m.wallet_pool_link).where(m.wallet_pool_link.c.address == a,
                                                                    m.wallet_pool_link.c.source.like("bot:%")))
                await conn.execute(delete(m.discovery_run).where(m.discovery_run.c.address == a, m.discovery_run.c.writer == "bot"))

    # ------------------------------------------------------------ validators

    async def list_validators(self, query: str | None = None) -> list[dict[str, Any]]:
        q = (
            select(m.pool_snapshot, m.pool.c.ref)
            .join(m.pool, m.pool.c.pool_id == m.pool_snapshot.c.pool_id)
            .order_by(m.pool_snapshot.c.total_stake.desc().nulls_last(), m.pool.c.ref)
        )
        if query:
            pattern = "%" + query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            q = q.where(m.pool_snapshot.c.description.ilike(pattern, escape="\\"))
        async with self.engine.connect() as conn:
            return [dict(r) for r in (await conn.execute(q)).mappings().all()]

    async def resolve_pool(self, arg: str) -> list[dict[str, Any]]:
        arg = arg.strip()
        async with self.engine.connect() as conn:
            base = select(m.pool.c.pool_id, m.pool.c.ref, m.pool_snapshot.c.description).outerjoin(
                m.pool_snapshot, m.pool_snapshot.c.pool_id == m.pool.c.pool_id)
            if POOL_RE.match(arg):
                pid = parse_pool_id(arg)
                rows = (await conn.execute(base.where(m.pool.c.pool_id == pid))).mappings().all()
                return [dict(r) for r in rows] or [{"pool_id": pid, "ref": None, "description": None}]
            if arg.isdigit() and len(arg) < 9:
                rows = (await conn.execute(base.where(m.pool.c.ref == int(arg)))).mappings().all()
                return [dict(r) for r in rows]
            if len(arg) > 64:
                raise UserError("Search text is too long.")
            pattern = "%" + arg.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            rows = (await conn.execute(base.where(m.pool_snapshot.c.description.ilike(pattern, escape="\\"))
                                       .order_by(m.pool.c.ref).limit(10))).mappings().all()
            return [dict(r) for r in rows]

    async def pool_by_ref(self, ref: int) -> dict[str, Any] | None:
        async with self.engine.connect() as conn:
            row = (await conn.execute(select(m.pool.c.pool_id, m.pool.c.ref).where(m.pool.c.ref == ref))).mappings().first()
        return dict(row) if row else None

    async def validator_snapshot(self, pool_id: bytes) -> dict[str, Any] | None:
        async with self.engine.connect() as conn:
            row = (await conn.execute(select(m.pool_snapshot).where(m.pool_snapshot.c.pool_id == pool_id))).mappings().first()
        return dict(row) if row else None

    async def delegators(self, pool_id: bytes) -> DelegatorList | Unavailable:
        impl = await self.expected_impl()
        if impl is None:
            return Unavailable("gate_closed", await self.gate_detail())
        pinned = await self.pinned()
        if isinstance(pinned, Unavailable):
            return pinned
        batch = await self.reader.read_many([self.reader.call("getPoolDelegators", pool_id)], pinned.number, impl)
        if batch.impl_changed:
            return Unavailable("gate_closed", "contract implementation changed; verification pending")
        result = batch.results[0]
        if isinstance(result, Unavailable):
            return result
        if batch.block != pinned.number or batch.implementation != impl or not isinstance(result, Ok):
            return Unavailable("transport", "list could not be verified at the pinned block")
        return DelegatorList(pool_id, pinned, impl, result.value)

    async def delegator_stakes(
        self, listing: DelegatorList, start: int, limit: int,
    ) -> list[tuple[str, Result]] | Unavailable:
        impl = await self.expected_impl()
        if impl is None:
            return Unavailable("gate_closed", await self.gate_detail())
        if impl != listing.implementation:
            return Unavailable("gate_closed", "contract implementation changed; reopen /delegators")
        addresses = listing.addresses[start : start + limit]
        if not addresses:
            return []
        calls = [
            self.reader.call(fn, listing.pool_id, address)
            for address in addresses for fn in ("getDelegator", "getPendingStakeInfo")
        ]
        batch = await self.reader.read_many(calls, listing.header.number, impl)
        if batch.impl_changed:
            return Unavailable("gate_closed", "contract implementation changed; verification pending")
        if batch.block != listing.header.number:
            return Unavailable("header_not_found", "pinned block no longer readable; reopen /delegators")
        if batch.implementation != impl:
            return Unavailable("transport", "stake reads could not be verified at the pinned block")
        return [(address, effective_stake(batch.results[2 * i], batch.results[2 * i + 1]))
                for i, address in enumerate(addresses)]

    async def refresh_validator(self, user_id: int, pool_id: bytes) -> dict[str, Any] | str:
        key = (user_id, pool_id)
        wait = self.refresh_cooldown.remaining(key)
        if wait > 0:
            return f"Refresh is rate-limited; try again in {int(wait) + 1} s."
        self.refresh_cooldown.hit(key)
        impl = await self.expected_impl()
        if impl is None:
            return "Refresh unavailable: contract upgrade verification pending."
        pinned = await self.pinned()
        if isinstance(pinned, Unavailable):
            return f"Chain data unavailable ({pinned.kind})."
        pools = await read_pools(self.reader, [pool_id], pinned.number, impl)
        pr: PoolRead = pools.pools[pool_id]
        if pools.impl_changed:
            return "Chain data unavailable: contract implementation changed; verification pending."
        return pool_row(pr, ts(pinned.timestamp))

    async def pool_names(self, pool_ids: list[bytes]) -> dict[bytes, str | None]:
        if not pool_ids:
            return {}
        async with self.engine.connect() as conn:
            rows = (await conn.execute(select(m.pool_snapshot.c.pool_id, m.pool_snapshot.c.description)
                                       .where(m.pool_snapshot.c.pool_id.in_(pool_ids)))).all()
        return {r.pool_id: r.description for r in rows}

    # ------------------------------------------------------------ watchlists

    async def _seed_alerts(self, conn: AsyncConnection, user_id: int, scopes: list[tuple[str, bytes]]) -> None:
        rows = [
            dict(user_id=user_id, scope_type=scope, scope_id=key, alert_type=kind,
                 bps=self.settings.alert_default_bps if kind in THRESHOLD_ALERTS else None)
            for scope, key in scopes for kind in ALERT_TYPES[scope]
        ]
        await conn.execute(pg_insert(m.alert_subscription).values(rows).on_conflict_do_nothing(
            index_elements=["user_id", "scope_type", "scope_id", "alert_type"]))

    @staticmethod
    def _remove_scope_alerts(user_id: int, scope: str, key: bytes):
        a = m.alert_subscription.c
        return delete(m.alert_subscription).where(a.user_id == user_id, a.scope_type == scope, a.scope_id == key)

    async def alerts(self, user_id: int) -> list[dict[str, Any]]:
        a, v, w = m.alert_subscription.c, m.watch_validator.c, m.watch_wallet.c
        async with self.engine.begin() as conn:
            await conn.execute(pg_insert(m.tg_user).values(user_id=user_id).on_conflict_do_nothing())
            pools = (await conn.execute(select(v.pool_id).where(v.user_id == user_id))).scalars().all()
            wallets = (await conn.execute(select(w.address).where(w.user_id == user_id))).scalars().all()
            # Existing M1 watchlists may not have explicit subscription rows yet.
            await self._seed_alerts(conn, user_id, [
                ("user", b""), *(("pool", p) for p in pools), *(("wallet", address) for address in wallets),
            ])
            query = (
                select(m.alert_subscription, m.pool.c.ref, w.label)
                .select_from(m.alert_subscription)
                .outerjoin(m.watch_validator, (a.scope_type == "pool") & (v.user_id == a.user_id) & (v.pool_id == a.scope_id))
                .outerjoin(m.pool, m.pool.c.pool_id == v.pool_id)
                .outerjoin(m.watch_wallet, (a.scope_type == "wallet") & (w.user_id == a.user_id) & (w.address == a.scope_id))
                .where(a.user_id == user_id, (v.pool_id.is_not(None) | w.address.is_not(None) | (a.scope_type == "user")))
                .order_by(a.id)
            )
            return [dict(row) for row in (await conn.execute(query)).mappings()]

    async def alert_threshold_editable(self, user_id: int, sub_id: int) -> bool:
        a = m.alert_subscription.c
        async with self.engine.connect() as conn:
            return (await conn.execute(select(a.id).where(
                a.user_id == user_id, a.id == sub_id, a.alert_type.in_(THRESHOLD_ALERTS)))).scalar() is not None

    async def toggle_alert(self, user_id: int, sub_id: int) -> bool:
        a = m.alert_subscription.c
        async with self.engine.begin() as conn:
            res = await conn.execute(update(m.alert_subscription).where(
                a.user_id == user_id, a.id == sub_id).values(enabled=~a.enabled))
        return bool(res.rowcount)

    async def set_alert_threshold(self, user_id: int, sub_id: int, text: str) -> bool:
        abs_wei, bps = parse_alert_threshold(text)
        a = m.alert_subscription.c
        async with self.engine.begin() as conn:
            res = await conn.execute(update(m.alert_subscription).where(
                a.user_id == user_id, a.id == sub_id, a.alert_type.in_(THRESHOLD_ALERTS)).values(abs_wei=abs_wei, bps=bps))
        return bool(res.rowcount)

    async def watch(self, user_id: int, pool_id: bytes) -> str:
        async with self.engine.begin() as conn:
            await self._lock_user(conn, user_id)
            n = (await conn.execute(select(func.count()).select_from(m.watch_validator).where(m.watch_validator.c.user_id == user_id))).scalar()
            exists = (await conn.execute(select(m.watch_validator.c.pool_id).where(
                m.watch_validator.c.user_id == user_id, m.watch_validator.c.pool_id == pool_id))).first()
            if exists:
                return "already"
            if n >= self.settings.max_watch_validators:
                return "cap"
            await conn.execute(insert(m.watch_validator).values(user_id=user_id, pool_id=pool_id))
            await self._seed_alerts(conn, user_id, [("user", b""), ("pool", pool_id)])
        return "added"

    async def unwatch(self, user_id: int, pool_id: bytes) -> bool:
        async with self.engine.begin() as conn:
            res = await conn.execute(delete(m.watch_validator).where(m.watch_validator.c.user_id == user_id,
                                                                    m.watch_validator.c.pool_id == pool_id))
            await conn.execute(self._remove_scope_alerts(user_id, "pool", pool_id))
        return bool(res.rowcount)

    async def watched(self, user_id: int) -> list[dict[str, Any]]:
        q = (select(m.watch_validator.c.pool_id, m.pool.c.ref, m.pool_snapshot.c.description)
             .outerjoin(m.pool, m.pool.c.pool_id == m.watch_validator.c.pool_id)
             .outerjoin(m.pool_snapshot, m.pool_snapshot.c.pool_id == m.watch_validator.c.pool_id)
             .where(m.watch_validator.c.user_id == user_id).order_by(m.pool.c.ref))
        async with self.engine.connect() as conn:
            return [dict(r) for r in (await conn.execute(q)).mappings().all()]

    # ------------------------------------------------------------ wallets

    async def add_wallet(self, user_id: int, address: bytes, label: str | None) -> str:
        async with self.engine.begin() as conn:
            await self._lock_user(conn, user_id)
            exists = (await conn.execute(select(m.watch_wallet.c.address).where(
                m.watch_wallet.c.user_id == user_id, m.watch_wallet.c.address == address))).first()
            if exists:
                if label:
                    await conn.execute(update(m.watch_wallet).where(m.watch_wallet.c.user_id == user_id,
                                                                    m.watch_wallet.c.address == address).values(label=label))
                return "already"
            n = (await conn.execute(select(func.count()).select_from(m.watch_wallet).where(m.watch_wallet.c.user_id == user_id))).scalar()
            if n >= self.settings.max_watch_wallets:
                return "cap"
            await conn.execute(insert(m.watch_wallet).values(user_id=user_id, address=address, label=label))
            await self._seed_alerts(conn, user_id, [("user", b""), ("wallet", address)])
        return "added"

    async def remove_wallet(self, user_id: int, address: bytes) -> bool:
        async with self.engine.begin() as conn:
            res = await conn.execute(delete(m.watch_wallet).where(m.watch_wallet.c.user_id == user_id, m.watch_wallet.c.address == address))
            await conn.execute(self._remove_scope_alerts(user_id, "wallet", address))
            await conn.execute(delete(m.wallet_pool_manual).where(m.wallet_pool_manual.c.user_id == user_id,
                                                                  m.wallet_pool_manual.c.address == address))
            await self._forget_orphans(conn, [address])
        return bool(res.rowcount)

    async def wallets(self, user_id: int) -> list[dict[str, Any]]:
        async with self.engine.connect() as conn:
            rows = (await conn.execute(select(m.watch_wallet).where(m.watch_wallet.c.user_id == user_id)
                                       .order_by(m.watch_wallet.c.created_at))).mappings().all()
        return [dict(r) for r in rows]

    async def add_manual_pool(self, user_id: int, address: bytes, pool_id: bytes) -> str:
        status = await self.add_wallet(user_id, address, None)
        if status == "cap":
            return "cap"
        async with self.engine.begin() as conn:
            await conn.execute(pg_insert(m.wallet_pool_manual).values(user_id=user_id, address=address, pool_id=pool_id)
                               .on_conflict_do_nothing())
        return "added"

    async def known_pools(self, user_id: int, address: bytes) -> tuple[list[bytes], set[bytes], set[bytes]]:
        async with self.engine.connect() as conn:
            known = await repo.wallet_pools(conn, address)
            manual = set((await conn.execute(select(m.wallet_pool_manual.c.pool_id).where(
                m.wallet_pool_manual.c.user_id == user_id, m.wallet_pool_manual.c.address == address))).scalars())
        pools: set[bytes] = set()
        for k, s in known.items():
            if k != "manual":
                pools |= s
        pools |= manual
        return sorted(pools), manual, known["owner"]

    async def last_discovery(self, address: bytes) -> dict[str, Any] | None:
        async with self.engine.connect() as conn:
            row = (await conn.execute(select(m.discovery_run).where(m.discovery_run.c.address == address)
                                      .order_by(m.discovery_run.c.ran_at.desc()).limit(1))).mappings().first()
        if not row:
            return None
        d = dict(row)
        d["probed"] = (d["sources"].get("s5") or {}).get("probed")
        return d

    # ------------------------------------------------------------ discovery and positions

    async def run_discovery(
        self, user_id: int, address: bytes, at: BlockHeader | None = None
    ) -> tuple[DiscoveryResult, datetime] | Unavailable | str:
        wait = self.discovery_cooldown.remaining(user_id)
        if wait > 0:
            return f"Discovery is rate-limited; try again in {int(wait) + 1} s."
        self.discovery_cooldown.hit(user_id)
        impl = await self.expected_impl()
        if impl is None:
            return Unavailable("gate_closed", await self.gate_detail())
        pinned = at or await self.pinned()
        if isinstance(pinned, Unavailable):
            return pinned
        async with self.engine.connect() as conn:
            registry = await repo.all_pool_ids(conn)
            known = await repo.wallet_pools(conn, address)
            manual = set((await conn.execute(select(m.wallet_pool_manual.c.pool_id).where(
                m.wallet_pool_manual.c.user_id == user_id, m.wallet_pool_manual.c.address == address))).scalars())
            has_baseline = await repo.get_baseline(conn) is not None
        indexed = (SourceOutcome("ok", known["participant"] | known["link_worker"] | known["owner"]) if has_baseline
                   else SourceOutcome("unavailable", set(), "not indexed yet"))
        result = await discover(self.reader, to_checksum_address(address), pinned.number, impl, registry, indexed, manual,
                                known["owner"])
        block_time = ts(pinned.timestamp) if result.block == pinned.number else None
        if block_time is None:
            hdr = await self.reader.header(result.block)
            block_time = ts(hdr.value.timestamp) if isinstance(hdr, Ok) else ts(pinned.timestamp)
        await self._store_discovery(address, result, block_time)
        return result, block_time

    async def _store_discovery(self, address: bytes, result: DiscoveryResult, block_time: datetime) -> None:
        sources = {k: {"status": v.status, "pools": len(v.pools), "detail": v.detail[:120]} for k, v in result.sources.items()}
        sources["s5"]["probed"] = result.probed_pools
        classes = {"0x" + p.hex(): c for p, c in result.classifications.items()}
        async with self.engine.begin() as conn:
            stmt = pg_insert(m.discovery_run).values(address=address, writer="bot", as_of_block=result.block,
                                                     as_of_time=block_time, sources=sources, classifications=classes)
            await conn.execute(stmt.on_conflict_do_update(index_elements=["address", "writer"], set_={
                "as_of_block": result.block, "as_of_time": block_time, "sources": sources,
                "classifications": classes, "ran_at": func.now()}))
            for key, outcome in result.sources.items():
                if key in ("s4", "s6"):
                    continue
                if outcome.status == "ok":
                    await conn.execute(delete(m.wallet_pool_link).where(
                        m.wallet_pool_link.c.address == address, m.wallet_pool_link.c.source == f"bot:{key}",
                        m.wallet_pool_link.c.pool_id.notin_(list(outcome.pools) or [b""])))
                for pid in outcome.pools:
                    ins = pg_insert(m.wallet_pool_link).values(address=address, pool_id=pid, source=f"bot:{key}",
                                                               as_of_block=result.block)
                    await conn.execute(ins.on_conflict_do_update(
                        index_elements=["address", "pool_id", "source"],
                        set_={"as_of_block": result.block, "updated_at": func.now()},
                        where=m.wallet_pool_link.c.as_of_block <= result.block))

    async def read_wallet(
        self, user_id: int, address: bytes, at: BlockHeader | None = None
    ) -> tuple[WalletRead | Unavailable | None, datetime | None]:
        pools, _manual, owner = await self.known_pools(user_id, address)
        if not pools:
            return None, None
        impl = await self.expected_impl()
        if impl is None:
            return Unavailable("gate_closed", await self.gate_detail()), None
        pinned = at or await self.pinned()
        if isinstance(pinned, Unavailable):
            return pinned, None
        wr = await read_positions(self.reader, to_checksum_address(address), pools, pinned.number, impl, owner)
        if wr.impl_changed:
            return Unavailable("gate_closed", "implementation changed"), None
        if all(isinstance(r, Unavailable) for r in (wr.current_epoch, wr.legacy_all)) and all(
            not p.all_ok for p in wr.positions.values()
        ):
            first = wr.current_epoch
            return (first if isinstance(first, Unavailable) else Unavailable("transport")), None
        bt = ts(pinned.timestamp) if wr.block == pinned.number else None
        return wr, bt

    # ------------------------------------------------------------ status

    async def status_data(self) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bytes | None]:
        async with self.engine.connect() as conn:
            cur = await repo.get_cursor(conn)
            base = await repo.get_baseline(conn)
            gate = await repo.get_gate(conn)
        return cur, base, gate["implementation"] if gate else None

    def is_admin(self, user_id: int | None) -> bool:
        return user_id is not None and user_id in self.settings.admin_user_ids

    async def admin_outbox_status(self, user_id: int) -> tuple[int, datetime | None]:
        if not self.is_admin(user_id):
            raise UserError("Admin status is restricted to configured admins.")
        q = m.notification_outbox.c
        async with self.engine.begin() as conn:
            await conn.execute(insert(m.admin_audit).values(admin_hash=hash_user_id(user_id), action="status"))
            backlog, oldest = (await conn.execute(select(func.count(), func.min(q.created_at)).where(
                q.status.in_(("pending", "retry", "sending"))))).one()
        return backlog, oldest

    async def admin_status(self, user_id: int) -> AdminStatus:
        """Outbox health and implementations awaiting a decision. Admins only; audited."""
        backlog, oldest = await self.admin_outbox_status(user_id)
        async with self.engine.connect() as conn:
            pending = await repo.pending_implementations(conn)
            decisions = await repo.unapplied_decisions(conn)
        return AdminStatus(backlog, oldest, pending, decisions)

    async def decide_implementation(self, user_id: int, text: str, decision: str) -> str:
        """Record an admin approval or rejection; the worker applies it, reopens the gate and replays."""
        if not self.is_admin(user_id):
            raise UserError("This command is restricted to configured admins.")
        assert decision in ("approved", "rejected")
        address = parse_impl_address(text)
        checksum = to_checksum_address(address)
        async with self.engine.begin() as conn:
            # The row lock serialises concurrent decisions for one address.
            row = await repo.get_impl(conn, address, for_update=True)
            if row is None:
                raise UserError("The worker has not seen this implementation. Check the address in /admin status.")
            status = row["gate_status"]
            # Compare with the newest recorded decision, not the last applied one: the worker applies only the
            # newest, so skipping a decision that differs from it would let an older one win.
            latest = await repo.latest_impl_decision(conn, address) or row["decision"]
            if decision == "rejected" and latest == "rejected":
                return f"{checksum} is already rejected."
            if status == "approved" and latest != "rejected":
                if decision == "approved":
                    return f"{checksum} is already approved."
                raise UserError("An approved implementation cannot be rejected with this command.")
            gate = await repo.get_gate(conn)
            decision_id = await repo.record_impl_decision(conn, address, decision, hash_user_id(user_id))
            verdict = (row["conformance_report"] or {}).get("verdict", "not probed")
            await conn.execute(insert(m.admin_audit).values(
                admin_hash=hash_user_id(user_id), action="approve_impl" if decision == "approved" else "reject_impl",
                details={"implementation": checksum, "decision_id": decision_id, "previous_status": status,
                         "probe_verdict": verdict},
            ))
        is_gate_impl = gate is not None and gate["implementation"] == address
        if decision == "approved":
            replay = ""
            if is_gate_impl and gate["upgrade_block"] is not None:
                replay = f" and replays from block {gate['upgrade_block']:,}"
            return (f"Approval recorded for {checksum} (status {status}, probe verdict {verdict}). The worker applies "
                    f"it on its next poll, reopens the upgrade gate{replay}.")
        if not is_gate_impl:
            return (f"Rejection recorded for {checksum} (probe verdict {verdict}). The worker will not open the "
                    f"upgrade gate on this implementation.")
        return (f"Rejection recorded for {checksum} (probe verdict {verdict}). The upgrade gate stays closed and "
                f"ingestion and alerts remain paused. The worker keeps checking the proxy: if it is upgraded to "
                f"another implementation, admins are alerted and can approve that one, and ingestion then resumes "
                f"from its upgrade block. Events from the period of the rejected implementation are not ingested.")

    async def heartbeat(self, ok: bool, error: str | None = None) -> None:
        endpoints = self.reader.rpc.endpoint_status()
        async with self.engine.begin() as conn:
            await repo.heartbeat(conn, "bot", ok, error, {"breaker": self.reader.rpc.breaker_state,
                                                         "rpc_endpoints": endpoints,
                                                         "rpc_requests": self.reader.rpc.stats.requests})
        if self.metrics is not None:
            record_rpc(self.metrics, endpoints)

