from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from datetime import datetime
from typing import Any

from sqlalchemy import and_, delete, func, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection

from pharos_chain.events import DecodedLog, jsonable

from . import models as m
from .rows import GLOBAL_COMPARE, POOL_COMPARE, POSITION_COMPARE, json_value

LOG_CURSOR = "logs"


# ---------------------------------------------------------------- gate and implementations


async def get_gate(conn: AsyncConnection) -> dict[str, Any] | None:
    row = (await conn.execute(select(m.gate_state))).mappings().first()
    return dict(row) if row else None


async def set_gate(
    conn: AsyncConnection, implementation: bytes, is_open: bool, reason: str | None, upgrade_block: int | None = None
) -> None:
    stmt = insert(m.gate_state).values(
        id=1, implementation=implementation, is_open=is_open, reason=reason, upgrade_block=upgrade_block
    )
    await conn.execute(
        stmt.on_conflict_do_update(
            index_elements=["id"],
            set_={
                "implementation": implementation,
                "is_open": is_open,
                "reason": reason,
                "upgrade_block": upgrade_block,
                "updated_at": func.now(),
            },
        )
    )


async def halt(conn: AsyncConnection, reason: str) -> None:
    await conn.execute(update(m.gate_state).values(halted=True, halt_reason=reason, is_open=False, updated_at=func.now()))


async def get_impl(conn: AsyncConnection, address: bytes, for_update: bool = False) -> dict[str, Any] | None:
    q = select(m.contract_implementation).where(m.contract_implementation.c.address == address)
    row = (await conn.execute(q.with_for_update() if for_update else q)).mappings().first()
    return dict(row) if row else None


async def seed_approved(conn: AsyncConnection, addresses: Iterable[bytes], abi_sha256: str) -> list[bytes]:
    """Approve configured implementations. An admin rejection in the database wins over the configuration;
    returns the configured addresses that were left rejected for that reason."""
    ci = m.contract_implementation
    skipped: list[bytes] = []
    for addr in addresses:
        stmt = insert(ci).values(
            address=addr, abi_sha256=abi_sha256, gate_status="approved", approved_by="config", approved_at=func.now()
        )
        await conn.execute(
            stmt.on_conflict_do_update(
                index_elements=["address"],
                set_={"gate_status": "approved", "approved_by": "config", "approved_at": func.now(), "updated_at": func.now()},
                where=(ci.c.gate_status != "approved") & ci.c.decision.is_distinct_from("rejected"),
            )
        )
        if (await conn.execute(select(ci.c.decision).where(ci.c.address == addr))).scalar() == "rejected":
            skipped.append(addr)
    return skipped


async def upsert_impl(
    conn: AsyncConnection,
    address: bytes,
    abi_sha256: str,
    gate_status: str | None = None,
    report: dict[str, Any] | None = None,
    first_seen_block: int | None = None,
    upgrade_tx: bytes | None = None,
) -> None:
    values: dict[str, Any] = {"address": address, "abi_sha256": abi_sha256, "gate_status": gate_status or "unknown"}
    sets: dict[str, Any] = {"updated_at": func.now()}
    if report is not None:
        values["conformance_report"] = report
        sets["conformance_report"] = report
    if first_seen_block is not None:
        values["first_seen_block"] = first_seen_block
        sets["first_seen_block"] = func.coalesce(m.contract_implementation.c.first_seen_block, first_seen_block)
    if upgrade_tx is not None:
        values["upgrade_tx"] = upgrade_tx
        sets["upgrade_tx"] = func.coalesce(m.contract_implementation.c.upgrade_tx, upgrade_tx)
    stmt = insert(m.contract_implementation).values(**values)
    if gate_status is not None:
        # An approval is never downgraded by a later probe, and an admin rejection is never lifted by one.
        sets["gate_status"] = text(
            "CASE WHEN contract_implementation.gate_status = 'approved' THEN 'approved' "
            "WHEN contract_implementation.decision = 'rejected' THEN 'rejected' ELSE excluded.gate_status END"
        )
    await conn.execute(stmt.on_conflict_do_update(index_elements=["address"], set_=sets))


async def record_impl_decision(conn: AsyncConnection, address: bytes, decision: str, admin_hash: str) -> int:
    """Bot side: persist an admin approval or rejection for the worker to apply."""
    return (await conn.execute(
        insert(m.implementation_decision).values(address=address, decision=decision, admin_hash=admin_hash)
        .returning(m.implementation_decision.c.id)
    )).scalar_one()


async def latest_impl_decision(conn: AsyncConnection, address: bytes) -> str | None:
    """The newest recorded admin decision for an address, applied or not. The worker applies only this one."""
    d = m.implementation_decision.c
    return (await conn.execute(
        select(d.decision).where(d.address == address).order_by(d.id.desc()).limit(1)
    )).scalar_one_or_none()


async def rejected_since(conn: AsyncConnection, block: int) -> int | None:
    """First block from `block` on at which a now rejected implementation became live, if any."""
    ci = m.contract_implementation.c
    return (await conn.execute(
        select(func.min(ci.first_seen_block)).where(ci.gate_status == "rejected", ci.first_seen_block >= block)
    )).scalar()


async def unapplied_decisions(conn: AsyncConnection) -> list[dict[str, Any]]:
    """The newest decision per address that the worker has not applied yet, oldest first."""
    d, ci = m.implementation_decision, m.contract_implementation
    newest = (
        select(d.c.address, func.max(d.c.id).label("id")).group_by(d.c.address).subquery()
    )
    rows = (await conn.execute(
        select(d).join(newest, d.c.id == newest.c.id)
        .outerjoin(ci, ci.c.address == d.c.address)
        .where(func.coalesce(ci.c.decision_id, 0) < d.c.id)
        .order_by(d.c.id)
    )).mappings().all()
    return [dict(r) for r in rows]


async def apply_impl_decision(conn: AsyncConnection, decision: dict[str, Any], abi_sha256: str) -> None:
    """Worker side: apply one admin decision to the allowlist. Idempotent per decision ID."""
    ci = m.contract_implementation
    approved = decision["decision"] == "approved"
    who = f"admin:{decision['admin_hash']}"
    values: dict[str, Any] = {
        "gate_status": "approved" if approved else "rejected", "decision": decision["decision"],
        "decided_by": who, "decided_at": decision["created_at"], "decision_id": decision["id"],
    }
    if approved:
        values.update(approved_by=who, approved_at=decision["created_at"])
    else:
        values.update(approved_by=None, approved_at=None)
    stmt = insert(ci).values(address=decision["address"], abi_sha256=abi_sha256, **values)
    await conn.execute(stmt.on_conflict_do_update(
        index_elements=["address"], set_={**values, "updated_at": func.now()},
        where=func.coalesce(ci.c.decision_id, 0) < decision["id"],
    ))


async def pending_implementations(conn: AsyncConnection) -> list[dict[str, Any]]:
    """Implementations that are neither approved nor rejected by an admin, newest first."""
    ci = m.contract_implementation
    rows = (await conn.execute(
        select(ci).where(ci.c.gate_status != "approved", ci.c.decision.is_distinct_from("rejected"))
        .order_by(ci.c.first_seen_block.desc().nulls_last(), ci.c.updated_at.desc())
    )).mappings().all()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------- cursor, baseline


async def get_cursor(conn: AsyncConnection, name: str = LOG_CURSOR) -> dict[str, Any] | None:
    row = (await conn.execute(select(m.sync_cursor).where(m.sync_cursor.c.name == name))).mappings().first()
    return dict(row) if row else None


async def set_cursor(
    conn: AsyncConnection, block: int, block_hash: bytes, block_time: datetime | None, name: str = LOG_CURSOR
) -> None:
    stmt = insert(m.sync_cursor).values(name=name, last_block=block, block_hash=block_hash, block_timestamp=block_time)
    await conn.execute(
        stmt.on_conflict_do_update(
            index_elements=["name"],
            set_={"last_block": block, "block_hash": block_hash, "block_timestamp": block_time, "updated_at": func.now()},
        )
    )


async def get_baseline(conn: AsyncConnection) -> dict[str, Any] | None:
    row = (await conn.execute(select(m.baseline))).mappings().first()
    return dict(row) if row else None


async def insert_baseline(conn: AsyncConnection, **values: Any) -> None:
    await conn.execute(insert(m.baseline).values(id=1, **values).on_conflict_do_nothing())


# ---------------------------------------------------------------- events and facts


def _event_index_fields(ev: DecodedLog) -> tuple[bytes | None, bytes | None, int | None]:
    a = ev.args
    pool = a.get("poolId")
    address = a.get("delegator") or a.get("user") or a.get("validator") or a.get("beneficiary")
    epoch_num = a.get("epochNumber")
    from .rows import addr_bytes

    return (
        pool if isinstance(pool, bytes) else None,
        addr_bytes(address) if isinstance(address, str) else None,
        epoch_num if isinstance(epoch_num, int) and epoch_num < 2**63 else None,
    )


async def insert_events(
    conn: AsyncConnection, events: Sequence[DecodedLog], implementation: Callable[[DecodedLog], bytes]
) -> list[DecodedLog]:
    """Insert idempotently; return events whose stored block hash differs (integrity incident)."""
    if not events:
        return []
    rows = []
    for ev in events:
        pool, address, ep = _event_index_fields(ev)
        rows.append(
            {
                "block_number": ev.block_number,
                "log_index": ev.log_index,
                "tx_hash": ev.tx_hash,
                "tx_index": ev.tx_index,
                "block_hash": ev.block_hash,
                "topic0": ev.topic0,
                "event_name": ev.name,
                "pool_id": pool,
                "address": address,
                "epoch": ep,
                "args": jsonable(ev.args),
                "raw_topics": list(ev.topics),
                "raw_data": ev.data,
                "decode_error": ev.error,
                "implementation": implementation(ev),
            }
        )
    await conn.execute(insert(m.chain_event).values(rows).on_conflict_do_nothing())
    keys = [(ev.block_number, ev.log_index) for ev in events]
    stored = (
        await conn.execute(
            select(m.chain_event.c.block_number, m.chain_event.c.log_index, m.chain_event.c.block_hash).where(
                m.chain_event.c.block_number.between(min(k[0] for k in keys), max(k[0] for k in keys))
            )
        )
    ).all()
    stored_hash = {(r.block_number, r.log_index): r.block_hash for r in stored}
    return [ev for ev in events if stored_hash.get((ev.block_number, ev.log_index)) not in (None, ev.block_hash)]


async def stored_block_hash(conn: AsyncConnection, block: int) -> bytes | None:
    return (
        await conn.execute(select(m.chain_event.c.block_hash).where(m.chain_event.c.block_number == block).limit(1))
    ).scalar()


async def upsert_epoch(
    conn: AsyncConnection,
    epoch_number: int,
    boundary_block: int | None,
    boundary_time: datetime | None,
    total_stake: int | None,
    active: Sequence[bytes] | None,
    source: str,
) -> None:
    values = dict(
        epoch_number=epoch_number,
        boundary_block=boundary_block,
        boundary_timestamp=boundary_time,
        total_stake=total_stake,
        active_count=len(active) if active is not None else None,
        source=source,
    )
    stmt = insert(m.epoch).values(**values)
    if source == "event":
        stmt = stmt.on_conflict_do_update(index_elements=["epoch_number"], set_={k: v for k, v in values.items() if k != "epoch_number"})
    else:
        stmt = stmt.on_conflict_do_nothing()
    await conn.execute(stmt)
    if active:
        await conn.execute(
            insert(m.epoch_active_validator)
            .values([{"epoch_number": epoch_number, "pool_id": p, "position": i} for i, p in enumerate(active)])
            .on_conflict_do_nothing()
        )


async def latest_event_epoch(conn: AsyncConnection) -> dict[str, Any] | None:
    row = (
        await conn.execute(select(m.epoch).where(m.epoch.c.source == "event").order_by(m.epoch.c.epoch_number.desc()).limit(1))
    ).mappings().first()
    return dict(row) if row else None


async def latest_epoch(conn: AsyncConnection) -> dict[str, Any] | None:
    row = (await conn.execute(select(m.epoch).order_by(m.epoch.c.epoch_number.desc()).limit(1))).mappings().first()
    return dict(row) if row else None


async def insert_reward(conn: AsyncConnection, **values: Any) -> None:
    await conn.execute(insert(m.validator_reward).values(**values).on_conflict_do_nothing())


async def register_pools(conn: AsyncConnection, pool_ids: Iterable[bytes], source: str, block: int | None) -> None:
    ids = list(dict.fromkeys(p for p in pool_ids if len(p) == 32))
    if not ids:
        return
    stmt = insert(m.pool).values([{"pool_id": p, "sources": [source], "first_seen_block": block} for p in ids])
    await conn.execute(
        stmt.on_conflict_do_update(
            index_elements=["pool_id"],
            set_={
                "sources": text(
                    "CASE WHEN :src = ANY(pool.sources) THEN pool.sources ELSE array_append(pool.sources, :src) END"
                ).bindparams(src=source),
                "updated_at": func.now(),
            },
            where=text("NOT (:src2 = ANY(pool.sources))").bindparams(src2=source),
        )
    )


async def set_pool_exists(conn: AsyncConnection, pool_id: bytes, exists: bool) -> None:
    await conn.execute(update(m.pool).where(m.pool.c.pool_id == pool_id, m.pool.c.pool_exists.is_distinct_from(exists)).values(pool_exists=exists, updated_at=func.now()))


async def all_pool_ids(conn: AsyncConnection) -> list[bytes]:
    return list((await conn.execute(select(m.pool.c.pool_id).order_by(m.pool.c.ref))).scalars())


async def upsert_participants(
    conn: AsyncConnection, pairs: Iterable[tuple[bytes, bytes]], source: str, block: int, listed: bool = False
) -> None:
    rows = [{"pool_id": p, "address": a, "source": source, "first_seen_block": block, "last_seen_block": block, "listed": listed}
            for p, a in dict.fromkeys(pairs)]
    if not rows:
        return
    stmt = insert(m.pool_participant).values(rows)
    sets: dict[str, Any] = {"last_seen_block": func.greatest(m.pool_participant.c.last_seen_block, stmt.excluded.last_seen_block)}
    if listed:
        sets["listed"] = True
    await conn.execute(stmt.on_conflict_do_update(index_elements=["pool_id", "address"], set_=sets))


async def set_pool_listing(conn: AsyncConnection, pool_id: bytes, listed: Sequence[bytes], block: int) -> None:
    await upsert_participants(conn, [(pool_id, a) for a in listed], "pool_list", block, listed=True)
    q = update(m.pool_participant).where(m.pool_participant.c.pool_id == pool_id, m.pool_participant.c.listed.is_(True))
    if listed:
        q = q.where(m.pool_participant.c.address.notin_(list(listed)))
    await conn.execute(q.values(listed=False))


# ---------------------------------------------------------------- dirty set


async def mark_dirty(conn: AsyncConnection, scope: str, ids: Iterable[bytes], block: int) -> None:
    rows = [{"scope": scope, "entity_id": i, "since_block": block} for i in dict.fromkeys(ids)]
    if rows:
        await conn.execute(insert(m.dirty_entity).values(rows).on_conflict_do_nothing())


async def get_dirty(conn: AsyncConnection) -> dict[str, set[bytes]]:
    out: dict[str, set[bytes]] = {"pool": set(), "wallet": set(), "position": set(), "global": set(), "discovery": set()}
    for r in (await conn.execute(select(m.dirty_entity.c.scope, m.dirty_entity.c.entity_id))).all():
        out[r.scope].add(r.entity_id)
    return out


async def clear_dirty(conn: AsyncConnection, scope: str, ids: Iterable[bytes]) -> None:
    ids = list(ids)
    if ids:
        await conn.execute(delete(m.dirty_entity).where(m.dirty_entity.c.scope == scope, m.dirty_entity.c.entity_id.in_(ids)))


# ---------------------------------------------------------------- snapshots with change detection


async def _write_snapshot(
    conn: AsyncConnection,
    table: Any,
    key_cols: Sequence[str],
    row: dict[str, Any],
    compare: Sequence[str],
    scope: str,
    scope_id: str,
) -> int | None:
    """Monotonic snapshot write. Returns the number of state changes, or None if the row was older than stored."""
    where = and_(*[table.c[k] == row[k] for k in key_cols])
    existing = (await conn.execute(select(table).where(where).with_for_update())).mappings().first()
    block = row["as_of_block"]
    if existing is not None and existing["as_of_block"] > block:
        return None
    avail: dict[str, str] = row["availability"]
    last_known: dict[str, Any] = dict(existing["last_known"]) if existing is not None else {}
    changes = []
    for field, st in avail.items():
        if st != "ok":
            continue
        new_v = json_value(row.get(field))
        if existing is not None and field in compare:
            if existing["availability"].get(field) == "ok":
                old_v = json_value(existing[field])
                old_block = existing["as_of_block"]
            elif field in last_known:
                old_v = last_known[field]["value"]
                old_block = last_known[field]["block"]
            else:
                old_v, old_block = None, None
            if old_block is not None and old_v != new_v:
                changes.append(
                    {
                        "block_time": row.get("as_of_time"),
                        "change_key": f"{scope}:{scope_id}:{field}:{block}",
                        "scope": scope,
                        "scope_id": scope_id,
                        "kind": field,
                        "old_value": {"v": old_v},
                        "new_value": {"v": new_v},
                        "from_block": old_block,
                        "to_block": block,
                    }
                )
        last_known[field] = {"value": new_v, "block": block}
    values = dict(row)
    values["last_known"] = last_known
    stmt = insert(table).values(**values)
    sets = {k: stmt.excluded[k] for k in values if k not in key_cols}
    sets["updated_at"] = func.now()
    await conn.execute(
        stmt.on_conflict_do_update(index_elements=list(key_cols), set_=sets, where=table.c.as_of_block <= stmt.excluded.as_of_block)
    )
    if changes:
        await conn.execute(insert(m.state_change).values(changes).on_conflict_do_nothing(index_elements=["change_key"]))
    return len(changes)


async def write_pool_snapshot(conn: AsyncConnection, row: dict[str, Any]) -> int | None:
    return await _write_snapshot(conn, m.pool_snapshot, ("pool_id",), row, POOL_COMPARE, "pool", row["pool_id"].hex())


async def write_global_snapshot(conn: AsyncConnection, row: dict[str, Any]) -> int | None:
    return await _write_snapshot(conn, m.global_snapshot, ("id",), row, GLOBAL_COMPARE, "global", "chain")


async def write_position_snapshot(conn: AsyncConnection, row: dict[str, Any]) -> int | None:
    sid = f"{row['address'].hex()}:{row['pool_id'].hex()}"
    return await _write_snapshot(conn, m.position_snapshot, ("address", "pool_id"), row, POSITION_COMPARE, "position", sid)


async def has_position_snapshot(conn: AsyncConnection, address: bytes, pool_id: bytes) -> bool:
    ps = m.position_snapshot.c
    return (await conn.execute(select(ps.address).where(ps.address == address, ps.pool_id == pool_id))).first() is not None


async def set_global_heads(conn: AsyncConnection, head: int | None, finalized: int | None) -> None:
    await conn.execute(update(m.global_snapshot).values(head_block=head, finalized_block=finalized))


# ---------------------------------------------------------------- withdrawals


async def record_queued_v5(
    conn: AsyncConnection, ev: DecodedLog, pool_id: bytes, address: bytes, request_id: int, values: dict[str, Any]
) -> None:
    existing = (
        await conn.execute(
            select(m.withdrawal_request.c.id).where(
                m.withdrawal_request.c.queued_block == ev.block_number,
                m.withdrawal_request.c.queued_log_index == ev.log_index,
            )
        )
    ).scalar()
    if existing is not None:
        return
    active = (
        await conn.execute(
            select(m.withdrawal_request.c.id, m.withdrawal_request.c.queued_block).where(
                m.withdrawal_request.c.kind == "v5",
                m.withdrawal_request.c.pool_id == pool_id,
                m.withdrawal_request.c.address == address,
                m.withdrawal_request.c.request_id == request_id,
                m.withdrawal_request.c.status == "active",
            )
        )
    ).first()
    if active is not None:
        if active.queued_block is None:
            await conn.execute(
                update(m.withdrawal_request)
                .where(m.withdrawal_request.c.id == active.id)
                .values(queued_block=ev.block_number, queued_log_index=ev.log_index, queued_tx=ev.tx_hash, **values)
            )
            return
        await conn.execute(
            update(m.withdrawal_request)
            .where(m.withdrawal_request.c.id == active.id)
            .values(status="disappeared", closed_block=ev.block_number)
        )
    await conn.execute(
        insert(m.withdrawal_request).values(
            kind="v5", pool_id=pool_id, address=address, request_id=request_id, status="active",
            queued_block=ev.block_number, queued_log_index=ev.log_index, queued_tx=ev.tx_hash,
            first_seen_block=ev.block_number, last_seen_block=ev.block_number, **values,
        )
    )


async def record_claimed_v5(conn: AsyncConnection, pool_id: bytes, address: bytes, request_id: int, block: int) -> None:
    await conn.execute(
        update(m.withdrawal_request)
        .where(
            m.withdrawal_request.c.kind == "v5",
            m.withdrawal_request.c.pool_id == pool_id,
            m.withdrawal_request.c.address == address,
            m.withdrawal_request.c.request_id == request_id,
            m.withdrawal_request.c.status == "active",
            or_(m.withdrawal_request.c.queued_block.is_(None), m.withdrawal_request.c.queued_block <= block),
        )
        .values(status="claimed", closed_block=block, last_seen_block=func.greatest(m.withdrawal_request.c.last_seen_block, block))
    )


async def sync_withdrawals(
    conn: AsyncConnection, kind: str, pool_id: bytes, address: bytes, current: dict[int, dict[str, Any]], block: int,
    *, baseline: bool = False, block_time: datetime | None = None,
) -> list[dict[str, Any]]:
    """Reconcile active requests of one kind for a position against a read at `block`. Returns state-change rows.

    On a baseline (the first reconcile of the position) requests that already existed are stored without
    a `withdrawal_new` change.
    """
    w = m.withdrawal_request
    rows = (
        await conn.execute(
            select(w).where(w.c.kind == kind, w.c.pool_id == pool_id, w.c.address == address, w.c.status == "active").with_for_update()
        )
    ).mappings().all()
    stored = {r["request_id"]: r for r in rows}
    changes: list[dict[str, Any]] = []
    sid = f"{address.hex()}:{pool_id.hex()}"
    for rid, vals in current.items():
        r = stored.get(rid)
        if r is None:
            await conn.execute(
                insert(w).values(kind=kind, pool_id=pool_id, address=address, request_id=rid, status="active",
                                 first_seen_block=block, last_seen_block=block, **vals)
            )
            if not baseline:
                changes.append({"change_key": f"withdrawal:{sid}:{kind}:{rid}:new:{block}", "scope": "withdrawal",
                                "scope_id": sid, "kind": "withdrawal_new", "old_value": None,
                                "new_value": {"v": json_value({"request_id": rid, **vals})}, "from_block": None,
                                "to_block": block, "block_time": block_time})
        elif r["last_seen_block"] <= block:
            await conn.execute(update(w).where(w.c.id == r["id"]).values(last_seen_block=block, **vals))
    for rid, r in stored.items():
        if rid not in current and r["first_seen_block"] <= block and (r["queued_block"] is None or r["queued_block"] <= block):
            await conn.execute(update(w).where(w.c.id == r["id"]).values(status="disappeared", closed_block=block))
            changes.append({"change_key": f"withdrawal:{sid}:{kind}:{rid}:gone:{block}", "scope": "withdrawal",
                            "scope_id": sid, "kind": "withdrawal_closed", "old_value": {"v": str(rid)}, "new_value": None,
                            "from_block": r["last_seen_block"], "to_block": block, "block_time": block_time})
    if changes:
        await conn.execute(insert(m.state_change).values(changes).on_conflict_do_nothing(index_elements=["change_key"]))
    return changes


# ---------------------------------------------------------------- tracked wallets


async def tracked_wallets(conn: AsyncConnection) -> list[bytes]:
    return list((await conn.execute(select(m.watch_wallet.c.address).distinct().order_by(m.watch_wallet.c.address))).scalars())


async def wallet_pools(conn: AsyncConnection, address: bytes) -> dict[str, set[bytes]]:
    """Known pools for a wallet from the DB, by origin."""
    out: dict[str, set[bytes]] = {"participant": set(), "link_worker": set(), "link_bot": set(), "manual": set(), "owner": set()}
    for r in (await conn.execute(select(m.pool_participant.c.pool_id).where(m.pool_participant.c.address == address))).all():
        out["participant"].add(r.pool_id)
    for r in (await conn.execute(select(m.wallet_pool_link.c.pool_id, m.wallet_pool_link.c.source).where(m.wallet_pool_link.c.address == address))).all():
        out["link_worker" if r.source.startswith("worker:") else "link_bot"].add(r.pool_id)
    for r in (await conn.execute(select(m.wallet_pool_manual.c.pool_id).where(m.wallet_pool_manual.c.address == address))).all():
        out["manual"].add(r.pool_id)
    for r in (await conn.execute(select(m.pool_snapshot.c.pool_id).where(m.pool_snapshot.c.owner == address))).all():
        out["owner"].add(r.pool_id)
    return out


async def heartbeat(
    conn: AsyncConnection, component: str, success: bool, error: str | None = None, details: dict[str, Any] | None = None
) -> None:
    values: dict[str, Any] = {"component": component, "beat_at": func.now(), "details": details or {}}
    sets: dict[str, Any] = {"beat_at": func.now()}
    if details is not None:
        sets["details"] = details
    if success:
        values["last_success"] = func.now()
        sets["last_success"] = func.now()
    if error:
        values["last_error"] = error[:500]
        values["last_error_at"] = func.now()
        sets["last_error"] = error[:500]
        sets["last_error_at"] = func.now()
    await conn.execute(insert(m.component_heartbeat).values(**values).on_conflict_do_update(index_elements=["component"], set_=sets))


async def unknown_event_count(conn: AsyncConnection) -> int:
    return int((await conn.execute(select(func.count()).select_from(m.chain_event).where(m.chain_event.c.event_name == "unknown"))).scalar() or 0)

