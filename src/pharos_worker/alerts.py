"""M2 rule evaluation and withdrawal observations written by reconciliation."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from pharos_bot.render import esc, fmt_wei, h, join, paginate, short_hex
from pharos_chain.reader import ChainReader
from pharos_chain.results import Ok
from pharos_chain.state import PositionRead
from pharos_store import models as m, repo
from pharos_store.rows import addr_bytes, addr_str, json_value

UserId = int
Change = Mapping[str, Any]


@dataclass(frozen=True)
class MonitorPoint:
    block: int
    implementation: str

    async def still_current(self, conn: AsyncConnection, *, lock: bool = True) -> bool:
        cursor = select(m.sync_cursor.c.last_block).where(m.sync_cursor.c.name == repo.LOG_CURSOR)
        if lock:
            cursor = cursor.with_for_update(read=True)
        if (await conn.execute(cursor)).scalar_one_or_none() != self.block:
            return False
        gate, impl = m.gate_state, m.contract_implementation
        stmt = select(gate.c.id).join(impl, gate.c.implementation == impl.c.address).where(
            gate.c.is_open, ~gate.c.halted, gate.c.implementation == addr_bytes(self.implementation),
            impl.c.gate_status == "approved",
        )
        if lock:
            stmt = stmt.with_for_update(read=True, of=(gate, impl))
        return (await conn.execute(stmt)).scalar_one_or_none() is not None

    async def is_unpaused(self, reader: ChainReader) -> bool:
        batch = await reader.read_many([reader.call("paused")], self.block, self.implementation)
        paused = batch.results[0]
        return (
            batch.block == self.block and not batch.impl_changed and batch.implementation == self.implementation
            and isinstance(paused, Ok) and paused.value is False
        )


@dataclass(frozen=True)
class Subscription:
    enabled: bool = True
    abs_wei: int | None = None
    bps: int | None = None

    def crosses(self, old: int, new: int, default_bps: int) -> bool:
        delta = abs(new - old)
        if not delta:
            return False
        bps = self.bps
        if bps is None and self.abs_wei is None:
            bps = default_bps
        return delta >= (self.abs_wei or 0) and delta * 10_000 >= (bps or 0) * old


async def subscriptions(conn: AsyncConnection) -> dict[tuple[UserId, str, bytes, str], Subscription]:
    rows = (await conn.execute(select(m.alert_subscription))).mappings()
    return {
        (r["user_id"], r["scope_type"], r["scope_id"], r["alert_type"]):
        Subscription(r["enabled"], r["abs_wei"], r["bps"])
        for r in rows
    }


def _quantity(value: Any) -> int | None:
    # Snapshot uints are stored as decimal strings; avoid float or Decimal rounding at the threshold.
    if type(value) is int and value >= 0:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 78:
        return int(value)
    return None


async def enqueue(
    conn: AsyncConnection, user: UserId, key: str, alert_type: str, payload: dict[str, Any],
    title: str, lines: list[str],
) -> None:
    pages = paginate(join([h("<b>{}</b>", title), *(esc(line) for line in lines)]))
    for number, page in enumerate(pages, start=1):
        stmt = insert(m.notification_outbox).values(
            user_id=user, dedup_key=key if number == 1 else f"{key}:p{number}", alert_type=alert_type,
            payload={**payload, "page": number, "pages": len(pages)} if len(pages) > 1 else payload,
            rendered_html=page.html, plain_text=page.plain,
        ).on_conflict_do_nothing(index_elements=["dedup_key"]).returning(m.notification_outbox.c.id)
        if (await conn.execute(stmt)).scalar_one_or_none() is None and number == 1:
            # The primary row covers the entire group; its pages committed together on the original pass.
            return


DELAYED_TYPE = "delayed_changes"


def fmt_age(seconds: float) -> str:
    seconds = int(seconds)
    if seconds % 3600 == 0:
        return f"{seconds // 3600} h"
    if seconds % 60 == 0:
        return f"{seconds // 60} min"
    return f"{seconds} s"


async def enqueue_delayed_summary(
    conn: AsyncConnection, user: UserId, key: str, payload: dict[str, Any], max_age_s: float,
) -> None:
    """Decision 4: one "delayed changes" notice instead of individual alerts older than MAX_ALERT_AGE_S.

    The dedup key makes replays and re-evaluation idempotent. A catch-up after a pause spans several
    evaluation passes and digests, so a notice is also skipped while the user already has one from the last
    MAX_ALERT_AGE_S: the user gets one notice per pause.
    """
    q = m.notification_outbox.c
    recent = (await conn.execute(select(q.id).where(
        q.user_id == user, q.alert_type == DELAYED_TYPE, q.created_at > func.now() - timedelta(seconds=max_age_s),
    ).limit(1))).scalar_one_or_none()
    if recent is not None:
        return
    await enqueue(conn, user, key, DELAYED_TYPE, payload, "Delayed changes not sent individually", [
        "Changes to validators or wallets you track were detected while monitoring was paused "
        "(for example while a contract upgrade was being verified, or during an outage).",
        f"Alerts for changes older than {fmt_age(max_age_s)} are not sent one by one.",
        "Check the current state with /validator, /positions and /epoch.",
    ])


def _target(change: Change) -> tuple[str, bytes, bytes] | None:
    """Return alert type, watch key and pool ID for alertable change kinds."""
    scope, kind = change["scope"], change["kind"]
    try:
        if scope == "pool" and kind in ("derived_status", "total_stake"):
            pool = bytes.fromhex(change["scope_id"])
            if len(pool) == 32:
                return ("validator_status" if kind == "derived_status" else "validator_stake"), pool, pool
        if (scope == "position" and kind in ("effective_stake", "pending_amount")) or (
            scope == "withdrawal" and kind in ("withdrawal_new", "withdrawal_claimable")
        ):
            wallet_hex, pool_hex = change["scope_id"].split(":")
            wallet, pool = bytes.fromhex(wallet_hex), bytes.fromhex(pool_hex)
            if len(wallet) == 20 and len(pool) == 32:
                return "position_change", wallet, pool
    except ValueError:
        pass
    return None


def _change_line(change: Change, sub: Subscription, default_bps: int, subject: str) -> str | None:
    kind = change["kind"]
    old = (change["old_value"] or {}).get("v")
    new = (change["new_value"] or {}).get("v")
    if kind == "derived_status":
        if old in _STATUSES and new in _STATUSES and old != new:
            return f"{subject}: {old} → {new}"
    elif kind in ("withdrawal_new", "withdrawal_claimable"):
        if isinstance(new, dict):
            disposition = "new withdrawal detected" if kind == "withdrawal_new" else "withdrawal became claimable"
            return f"{subject}: {disposition} ({fmt_wei(_quantity(new.get('amount')), max_frac=18)})"
    else:
        before, after = _quantity(old), _quantity(new)
        if before is not None and after is not None and sub.crosses(before, after, default_bps):
            field = {"total_stake": "total stake", "effective_stake": "effective stake", "pending_amount": "pending stake"}[kind]
            return f"{subject}: {field} {fmt_wei(before, max_frac=18)} → {fmt_wei(after, max_frac=18)}"
    return None


_STATUSES = ("pending_exit", "active", "pending_add", "bootstrapping", "inactive", "not_found")


async def evaluate_changes(
    conn: AsyncConnection, block: int, default_bps: int, before_commit: Callable[[], None],
    *, max_age_s: float | None = None, now: datetime | None = None,
) -> bool:
    """Evaluate one ordered pass; caller checks monitoring state and owns the transaction.

    With `max_age_s`, a change whose block time is older than `now - max_age_s` does not produce its
    alert; each user who would have received one gets a single delayed-changes notice instead.
    """
    cutoff = now - timedelta(seconds=max_age_s) if max_age_s is not None and now is not None else None
    s = m.state_change
    changes = (await conn.execute(
        select(s).where(~s.c.evaluated, s.c.to_block <= block).order_by(s.c.id).with_for_update()
    )).mappings().all()
    if not changes:
        return False
    subs = await subscriptions(conn)
    pool_users: dict[bytes, list[UserId]] = defaultdict(list)
    wallet_users: dict[bytes, list[UserId]] = defaultdict(list)
    for watch, key, index in (
        (m.watch_validator, m.watch_validator.c.pool_id, pool_users),
        (m.watch_wallet, m.watch_wallet.c.address, wallet_users),
    ):
        for user, scope_id in (await conn.execute(
            select(watch.c.user_id, key).join(m.tg_user, watch.c.user_id == m.tg_user.c.user_id)
            .where(m.tg_user.c.blocked_at.is_(None)).order_by(watch.c.user_id)
        )):
            index[scope_id].append(user)

    groups: dict[UserId, list[tuple[int, str, str]]] = defaultdict(list)
    delayed: dict[UserId, list[int]] = defaultdict(list)
    for change in changes:
        target = _target(change)
        if target is None:
            continue
        alert_type, key, pool = target
        is_position = alert_type == "position_change"
        subject = f"Wallet {short_hex(key)} / {short_hex(pool)}" if is_position else f"Validator {short_hex(pool)}"
        stale = cutoff is not None and change["block_time"] is not None and change["block_time"] < cutoff
        for user in (wallet_users if is_position else pool_users)[key]:
            sub = subs.get((user, "wallet" if is_position else "pool", key, alert_type), Subscription())
            line = _change_line(change, sub, default_bps, subject) if sub.enabled else None
            if line is None:
                continue
            if stale:
                delayed[user].append(change["id"])
            elif alert_type == "validator_status":
                await enqueue(conn, user, f"vs:{user}:{pool.hex()}:{change['to_block']}", alert_type,
                              {"change_id": change["id"]}, "Validator status change detected", [line])
            else:
                groups[user].append((change["id"], alert_type, line))

    for user, group in groups.items():
        ids = [row[0] for row in group]
        # A mixed group uses an existing alert type; payload retains the individual rule types.
        types = sorted({row[1] for row in group})
        await enqueue(conn, user, f"sd:{user}:{ids[-1]}", types[0],
                      {"change_ids": ids, "alert_types": types}, "Stake or position change detected",
                      [row[2] for row in group])
    for user, ids in delayed.items():
        assert max_age_s is not None
        await enqueue_delayed_summary(conn, user, f"dl:{user}:c{ids[-1]}", {"change_ids": ids}, max_age_s)
    await conn.execute(update(s).where(s.c.id.in_([r["id"] for r in changes])).values(evaluated=True))
    before_commit()
    return True


async def observe_withdrawals(
    conn: AsyncConnection, pos: PositionRead, wallet: bytes, kind: str, current: dict[int, dict[str, Any]],
    *, baseline: bool = False, block_time: datetime | None = None,
) -> None:
    """Reconcile requests, then detect new event-backed requests and claimability from the same pinned read.

    On a baseline (the first reconcile of the position) existing requests and their claimability are
    recorded without `withdrawal_new` or `withdrawal_claimable` changes.
    """
    block = pos.block
    await repo.sync_withdrawals(conn, kind, pos.pool_id, wallet, current, block, baseline=baseline,
                                block_time=block_time)
    if not isinstance(pos.current_epoch, Ok) or pos.current_epoch.block != block or not current:
        return
    w = m.withdrawal_request
    rows = (await conn.execute(select(w).where(
        w.c.kind == kind, w.c.pool_id == pos.pool_id, w.c.address == wallet, w.c.status == "active",
        w.c.request_id.in_(current), w.c.last_seen_block <= block, w.c.first_seen_block <= block,
    ).with_for_update())).mappings().all()
    sid = f"{wallet.hex()}:{pos.pool_id.hex()}"
    changes = []
    for row in rows:
        rid = row["request_id"]
        vals = current[rid]
        claimable = pos.current_epoch.value >= vals["unlock_epoch"]
        trigger = None
        if baseline:
            pass  # Store claimability below without alerting on requests that predate tracking.
        elif row["claimable"] is None and row["queued_block"] is not None:
            # V5 queue logs pre-create the record; require the contract read to confirm the request.
            trigger = "new"
        elif row["claimable"] is False and claimable:
            trigger = "claimable"
        if trigger is not None:
            changes.append(dict(
                change_key=f"withdrawal:{sid}:{kind}:{rid}:{trigger}:{block}", scope="withdrawal", scope_id=sid,
                kind=f"withdrawal_{trigger}", old_value=None, new_value={"v": json_value({"request_id": rid, **vals})},
                from_block=None, to_block=block, block_time=block_time,
            ))
        if row["claimable"] is not claimable:
            await conn.execute(update(w).where(w.c.id == row["id"]).values(claimable=claimable))
    if changes:
        await conn.execute(insert(m.state_change).values(changes).on_conflict_do_nothing(index_elements=["change_key"]))


async def monitor_point(conn: AsyncConnection) -> MonitorPoint | None:
    gate = await repo.get_gate(conn)
    cur = await repo.get_cursor(conn)
    if not gate or not cur or not gate["is_open"] or gate["halted"]:
        return None
    implementation = addr_str(gate["implementation"])
    if implementation is None:
        return None
    point = MonitorPoint(cur["last_block"], implementation)
    return point if await point.still_current(conn, lock=False) else None
