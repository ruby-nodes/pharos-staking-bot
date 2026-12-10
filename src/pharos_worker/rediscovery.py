from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from datetime import datetime

from eth_utils import to_checksum_address
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from pharos_bot.render import h, to_plain
from pharos_chain.abi import AbiBundle
from pharos_chain.discovery import DiscoveryResult, SourceOutcome, discover
from pharos_chain.events import DecodedLog
from pharos_chain.reader import ChainReader
from pharos_store import models as m
from pharos_store import repo
from pharos_store.rows import addr_bytes

log = logging.getLogger(__name__)
FOUND = frozenset({"active", "pending_only", "withdrawal_only", "rewards_only"})


async def queue_rediscovery(
    conn: AsyncConnection, bundle: AbiBundle, events: Iterable[DecodedLog], tracked: set[bytes]
) -> None:
    remaining = set(tracked)
    for event in events:
        if not remaining:
            break
        if event.name == "EpochChange":
            await repo.mark_dirty(conn, "discovery", sorted(remaining), event.block_number)
            break
        spec = bundle.events_by_topic.get(event.topic0) if event.topic0 else None
        if not spec or event.error:
            continue
        touched = {addr_bytes(value) for name, abi_type in (*spec.indexed, *spec.data)
                   if abi_type == "address" and isinstance(value := event.args.get(name), str)} & remaining
        if touched:
            await repo.mark_dirty(conn, "discovery", sorted(touched), event.block_number)
            remaining.difference_update(touched)


async def rediscover_wallet(
    engine: AsyncEngine,
    reader: ChainReader,
    address: bytes,
    block: int,
    block_time: datetime,
    implementation: str,
    before_commit: Callable[[], None] = lambda: None,
) -> DiscoveryResult:
    async with engine.connect() as conn:
        registry = await repo.all_pool_ids(conn)
        known = await repo.wallet_pools(conn, address)
    indexed = SourceOutcome("ok", known["participant"] | known["link_worker"] | known["owner"])
    result = await discover(reader, to_checksum_address(address), block, implementation, registry, indexed,
                            known["manual"], known["owner"])
    if result.impl_changed or result.block != block or (result.wallet is not None and result.wallet.block != block):
        log.warning("wallet rediscovery could not finish at the pinned block", extra={"block": block})
        return result
    complete = result.all_ok and "unavailable" not in result.classifications.values()
    async with engine.begin() as conn:
        gate = await repo.get_gate(conn)
        if not gate or not gate["is_open"] or gate["implementation"] != addr_bytes(implementation):
            return result
        watches = await conn.execute(
            select(m.watch_wallet.c.user_id, m.tg_user.c.blocked_at)
            .join(m.tg_user, m.tg_user.c.user_id == m.watch_wallet.c.user_id)
            .where(m.watch_wallet.c.address == address)
            .order_by(m.watch_wallet.c.user_id)
            .with_for_update(read=True, key_share=True, of=m.tg_user)
        )
        recipients = watches.all()
        if recipients:
            await _persist_discovery(conn, address, result, block_time, [w.user_id for w in recipients if not w.blocked_at])
        if complete or not recipients:
            await repo.clear_dirty(conn, "discovery", [address])
        before_commit()
    if not complete:
        log.warning("wallet rediscovery incomplete; leaving it queued", extra={"block": block})
    return result


async def _persist_discovery(
    conn: AsyncConnection, address: bytes, result: DiscoveryResult, block_time: datetime, recipients: list[int]
) -> None:
    block = result.block
    runs = m.discovery_run.c
    previous = (await conn.execute(select(runs.writer, runs.as_of_block, runs.classifications)
                                   .where(runs.address == address))).all()
    if any(row.writer == "worker" and row.as_of_block > block for row in previous):
        return
    known = await repo.wallet_pools(conn, address)
    already_found = {p.hex() for p in known["link_worker"]}
    already_found.update(key.removeprefix("0x") for row in previous for key, status in row.classifications.items()
                         if status in FOUND and row.writer == "bot")
    sources = {key: {"status": outcome.status, "pools": len(outcome.pools), "detail": outcome.detail[:120]}
               for key, outcome in result.sources.items()}
    sources["s5"]["probed"] = result.probed_pools
    values = {"as_of_block": block, "as_of_time": block_time, "sources": sources,
              "classifications": {"0x" + pool.hex(): status for pool, status in result.classifications.items()}}
    run = insert(m.discovery_run).values(address=address, writer="worker", **values)
    await conn.execute(run.on_conflict_do_update(
        index_elements=[runs.address, runs.writer], set_={**values, "ran_at": func.now()},
        where=runs.as_of_block <= block,
    ))
    verified = {
        pool: source for pool, status in result.classifications.items() if status in FOUND
        if (source := next((key for key, outcome in result.sources.items()
                           if key != "s6" and pool in outcome.pools), None)) is not None
    }
    if not verified:
        return
    await repo.register_pools(conn, verified, "discovery", block)
    await conn.execute(insert(m.wallet_pool_link).values([
        {"address": address, "pool_id": pool, "source": f"worker:{source}", "as_of_block": block}
        for pool, source in verified.items()
    ]).on_conflict_do_nothing())
    await repo.mark_dirty(conn, "wallet", [address], block)
    newfound = sorted(pool for pool in verified if pool.hex() not in already_found)
    if not newfound or not recipients:
        return
    manual = set((await conn.execute(select(m.wallet_pool_manual.c.user_id, m.wallet_pool_manual.c.pool_id).where(
        m.wallet_pool_manual.c.address == address, m.wallet_pool_manual.c.user_id.in_(recipients)
    ))).tuples())
    wallet = to_checksum_address(address)
    for pool in newfound:
        pool_hex = pool.hex()
        body = h("New staking pool found for <code>{}</code> and added to tracking.\n"
                 "Pool: <code>0x{}</code>\nAs of block {}. You can still add missing pools with /addpool.",
                 wallet, pool_hex, block)
        rows = [
            {"user_id": user, "dedup_key": f"wd:{user}:{address.hex()}:{pool_hex}", "alert_type": "wallet_discovery",
             "payload": {"address": wallet, "pool_id": "0x" + pool_hex, "block": block},
             "rendered_html": str(body), "plain_text": to_plain(body)}
            for user in recipients if (user, pool) not in manual
        ]
        if rows:
            await conn.execute(insert(m.notification_outbox).values(rows).on_conflict_do_nothing(
                index_elements=[m.notification_outbox.c.dedup_key],
            ))
