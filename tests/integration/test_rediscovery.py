from __future__ import annotations

import pytest
from sqlalchemy import insert, select

from fakechain import NEW_IMPL, OLD_IMPL, FakePosition
from helpers import make_reader, make_settings
from pharos_chain.events import decode_log
from pharos_store import models as m
from pharos_store import repo
from pharos_store.db import make_engine
from pharos_store.rows import addr_bytes, ts
from pharos_worker.rediscovery import queue_rediscovery, rediscover_wallet
from pharos_worker.worker import Worker
from scenario import E18, P1, P2, P3, W1, W2, scenario

pytestmark = pytest.mark.integration


async def test_epoch_and_wallet_event_queue_rediscovery(db_url: str) -> None:
    chain = scenario()
    engine = make_engine(db_url)
    reader = make_reader(chain, make_settings(db_url))
    tracked = {addr_bytes(W1), addr_bytes(W2)}
    events = {event.name: event for raw in chain.logs
              if (event := decode_log(reader.bundle, raw)).name in {"StakeDelegated", "EpochChange"}}
    try:
        async with engine.begin() as conn:
            await queue_rediscovery(conn, reader.bundle, [events["StakeDelegated"]], tracked)
            assert (await repo.get_dirty(conn))["discovery"] == {addr_bytes(W1)}
            await queue_rediscovery(conn, reader.bundle, [events["EpochChange"]], tracked)
            assert (await repo.get_dirty(conn))["discovery"] == tracked
    finally:
        await reader.rpc.aclose()
        await engine.dispose()


async def test_worker_discovers_and_notifies_only_new_untracked_pools(db_url: str) -> None:
    chain = scenario()
    engine = make_engine(db_url)
    reader = make_reader(chain, make_settings(db_url))
    address = addr_bytes(W1)
    block = 2995
    block_time = ts(chain.base_ts + block)
    try:
        async with engine.begin() as conn:
            await repo.set_gate(conn, addr_bytes(NEW_IMPL), True, None)
            await repo.register_pools(conn, [P1, P2, P3], "all_validators", block)
            await conn.execute(insert(m.tg_user), [{"user_id": 41}, {"user_id": 42}])
            await conn.execute(insert(m.watch_wallet), [{"user_id": uid, "address": address} for uid in (41, 42)])
            await conn.execute(insert(m.wallet_pool_manual).values(user_id=42, address=address, pool_id=P2))
            await conn.execute(insert(m.discovery_run).values(
                address=address, writer="bot", as_of_block=block - 1, as_of_time=block_time, sources={},
                classifications={"0x" + P1.hex(): "active", "0x" + P3.hex(): "withdrawal_only"},
            ))
        for _ in range(2):
            async with engine.begin() as conn:
                await repo.mark_dirty(conn, "discovery", [address], block)
            result = await rediscover_wallet(engine, reader, address, block, block_time, NEW_IMPL)
            assert result.classifications[P2] == "pending_only"
        async with engine.connect() as conn:
            assert (await repo.wallet_pools(conn, address))["link_worker"] == {P1, P2, P3}
            queue = await repo.get_dirty(conn)
            assert not queue["discovery"] and queue["wallet"] == {address}
            notice = (await conn.execute(select(m.notification_outbox))).mappings().one()
            assert notice["user_id"] == 41 and notice["payload"]["pool_id"] == "0x" + P2.hex()
    finally:
        await reader.rpc.aclose()
        await engine.dispose()


async def test_worker_never_adds_pools_when_implementation_changed(db_url: str) -> None:
    chain = scenario()
    engine = make_engine(db_url)
    reader = make_reader(chain, make_settings(db_url))
    address = addr_bytes(W1)
    block = 2995
    try:
        async with engine.begin() as conn:
            await repo.set_gate(conn, addr_bytes(OLD_IMPL), True, None)
            await repo.register_pools(conn, [P1, P2, P3], "all_validators", block)
            await repo.mark_dirty(conn, "discovery", [address], block)
        result = await rediscover_wallet(engine, reader, address, block, ts(chain.base_ts + block), OLD_IMPL)
        assert result.impl_changed and result.implementation == NEW_IMPL
        async with engine.connect() as conn:
            assert (await repo.get_dirty(conn))["discovery"] == {address}
            assert (await conn.execute(select(m.discovery_run))).first() is None
            assert (await conn.execute(select(m.notification_outbox))).first() is None
    finally:
        await reader.rpc.aclose()
        await engine.dispose()


async def test_worker_tick_discovers_unlisted_wallet_positions_at_epoch(db_url: str) -> None:
    chain = scenario()
    chain.mutate(3500, lambda state: state.positions.update({(P1, W2): FakePosition(stake=E18, principal=E18)}))
    engine = make_engine(db_url)
    settings = make_settings(db_url)
    reader = make_reader(chain, settings)
    w1, w2 = addr_bytes(W1), addr_bytes(W2)
    try:
        worker = Worker(engine, reader, settings)
        await worker.gate.startup()
        async with engine.begin() as conn:
            await conn.execute(insert(m.tg_user), [{"user_id": 41}, {"user_id": 42}])
            await conn.execute(insert(m.watch_wallet), [{"user_id": 41, "address": w1}, {"user_id": 42, "address": w2}])
        assert await worker.tick() == "ok"
        chain.head = 3250
        assert await worker.tick() == "ok"
        async with engine.connect() as conn:
            assert (await repo.wallet_pools(conn, w1))["link_worker"]
            assert not (await repo.wallet_pools(conn, w2))["link_worker"]
        chain.head = 3600
        assert await worker.tick() == "ok"
        async with engine.connect() as conn:
            assert P1 in (await repo.wallet_pools(conn, w2))["link_worker"]
            row = (await conn.execute(select(m.position_snapshot).where(
                m.position_snapshot.c.address == w2, m.position_snapshot.c.pool_id == P1,
            ))).mappings().one()
            assert row["effective_stake"] == E18
            notices = list((await conn.execute(select(m.notification_outbox.c.payload).where(
                m.notification_outbox.c.user_id == 42, m.notification_outbox.c.alert_type == "wallet_discovery",
            ))).scalars())
            assert sum(p["pool_id"] == "0x" + P1.hex() for p in notices) == 1
    finally:
        await reader.rpc.aclose()
        await engine.dispose()
