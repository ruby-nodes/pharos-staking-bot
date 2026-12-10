"""Retention jobs for chain_event, state_change and terminal outbox rows.

Nothing that a pending replay could need is deleted: rows at or after the current cursor or the earliest
unapproved upgrade block are kept, as are unevaluated state changes and outbox rows that are still pending,
retrying or being sent. Deletes run in bounded batches, each in its own transaction, so a crash between
batches only leaves less to delete on the next run.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import Table, func, select, tuple_
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from pharos_common.settings import Settings
from pharos_store import models as m
from pharos_store import repo

log = logging.getLogger(__name__)
BATCH = 5000
TERMINAL_OUTBOX = ("sent", "dead", "suppressed")


@dataclass
class RetentionResult:
    protect_block: int | None
    chain_event: int = 0
    state_change: int = 0
    outbox: int = 0


async def protected_block(conn: AsyncConnection) -> int | None:
    """Lowest block a pending replay could start from: rows at or after it are kept. None keeps all chain rows."""
    cur = await repo.get_cursor(conn)
    if cur is None:
        return None
    candidates = [cur["last_block"]]
    gate = await repo.get_gate(conn)
    if gate and not gate["is_open"] and gate["upgrade_block"] is not None:
        candidates.append(gate["upgrade_block"])
    ci = m.contract_implementation.c
    pending = (await conn.execute(select(func.min(ci.first_seen_block)).where(
        ci.gate_status != "approved", ci.decision.is_distinct_from("rejected"),
    ))).scalar()
    if pending is not None:
        candidates.append(pending)
    return min(candidates)


async def _purge(engine: AsyncEngine, table: Table, keys: list, where: list, crash: Callable[[str], None]) -> int:
    total = 0
    while True:
        async with engine.begin() as conn:
            batch = select(*keys).where(*where).limit(BATCH)
            key = keys[0] if len(keys) == 1 else tuple_(*keys)
            deleted = (await conn.execute(table.delete().where(key.in_(batch)))).rowcount or 0
            crash("retention:before_commit")
        total += deleted
        if deleted:
            crash("retention:after_batch")
        if deleted < BATCH:
            return total


async def run_retention(
    engine: AsyncEngine, settings: Settings, *, now: datetime | None = None,
    crash: Callable[[str], None] = lambda _: None,
) -> RetentionResult:
    now = now or datetime.now(UTC)
    async with engine.connect() as conn:
        protect = await protected_block(conn)
    result = RetentionResult(protect)
    ev, sc, ob = m.chain_event, m.state_change, m.notification_outbox
    if protect is not None:
        result.chain_event = await _purge(engine, ev, [ev.c.block_number, ev.c.log_index], [
            ev.c.block_number < protect,
            ev.c.inserted_at < now - timedelta(days=settings.chain_event_retention_days),
        ], crash)
        result.state_change = await _purge(engine, sc, [sc.c.id], [
            sc.c.evaluated, sc.c.to_block < protect,
            sc.c.created_at < now - timedelta(days=settings.state_change_retention_days),
        ], crash)
    result.outbox = await _purge(engine, ob, [ob.c.id], [
        ob.c.status.in_(TERMINAL_OUTBOX),
        ob.c.created_at < now - timedelta(days=settings.outbox_retention_days),
    ], crash)
    log.info("retention finished", extra={"protect_block": protect, "chain_event": result.chain_event,
                                          "state_change": result.state_change, "outbox": result.outbox})
    return result
