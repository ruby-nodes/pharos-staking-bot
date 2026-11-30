from __future__ import annotations

import pytest
from sqlalchemy import insert, select, text

from helpers import dump_chain_state, make_reader, make_settings, run_until_idle
from pharos_store import models as m
from pharos_store.db import make_engine
from pharos_store.rows import addr_bytes
from pharos_worker.worker import CrashPoint, Worker
from scenario import E18, OWNER1, P1, P2, P3, W1, W2, scenario

pytestmark = pytest.mark.integration


async def track(engine, *wallets: str) -> None:  # noqa: ANN001
    async with engine.begin() as conn:
        await conn.execute(insert(m.tg_user).values(user_id=42))
        for w in wallets:
            await conn.execute(insert(m.watch_wallet).values(user_id=42, address=addr_bytes(w)))
        await conn.execute(insert(m.wallet_pool_link).values(address=addr_bytes(W1), pool_id=P2, source="bot:s5", as_of_block=1))


async def make_worker(db_url: str, chain, **over) -> Worker:  # noqa: ANN001
    settings = make_settings(db_url, **over)
    engine = make_engine(db_url)
    reader = make_reader(chain, settings)
    w = Worker(engine, reader, settings)
    await w.gate.startup()
    return w


async def full_run(db_url: str, crash_at: dict[str, int] | None = None) -> Worker:
    chain = scenario()
    w = await make_worker(db_url, chain)
    await track(w.engine, W1, W2, OWNER1)
    assert await run_until_idle(w) == ["ok"]
    chain.head = 6000
    if crash_at:
        counts: dict[str, int] = {}

        def hook(point: str) -> None:
            counts[point] = counts.get(point, 0) + 1
            if crash_at.get(point) == counts[point]:
                raise CrashPoint(point)

        w.crash_hook = hook
        with pytest.raises(CrashPoint):
            await run_until_idle(w)
        await w.engine.dispose()
        w = await make_worker(db_url, chain)
    await run_until_idle(w)
    return w


async def test_baseline_ingestion_reconciliation(db_url: str) -> None:
    w = await full_run(db_url)
    async with w.engine.connect() as conn:
        base = (await conn.execute(select(m.baseline))).mappings().one()
        assert base["block_number"] == 2995
        assert base["last_epoch_found"] == 100
        assert "No history before this block" in base["statement"]
        cur = (await conn.execute(select(m.sync_cursor))).mappings().one()
        assert cur["last_block"] == 5995
        epochs = {r.epoch_number: r for r in (await conn.execute(select(m.epoch))).all()}
        assert epochs[100].source == "event" and epochs[100].boundary_block == 2500
        assert epochs[101].boundary_block == 3500 and epochs[101].total_stake == 1560 * E18
        assert epochs[100].boundary_timestamp.tzinfo is not None
        reward = (await conn.execute(select(m.validator_reward))).mappings().one()
        assert reward["total_reward"] == 5 * E18
        snaps = {r.pool_id: r for r in (await conn.execute(select(m.pool_snapshot))).all()}
        assert snaps[P1].total_stake == 1030 * E18
        assert snaps[P1].as_of_block == 4995
        assert snaps[P2].as_of_block == 5995
        assert snaps[P1].derived_status == "active"
        assert snaps[P3].derived_status == "pending_exit"
        assert snaps[P2].commission_rate == 1000
        assert snaps[P1].owner_reward == 5 * E18
        assert snaps[P1].description == "Alpha <b>node</b>"
        pos = {(r.address, r.pool_id): r for r in (await conn.execute(select(m.position_snapshot))).all()}
        w1p1 = pos[(addr_bytes(W1), P1)]
        assert w1p1.effective_stake == 130 * E18
        w1p2 = pos[(addr_bytes(W1), P2)]
        assert w1p2.effective_stake == 7 * E18 and w1p2.pending_amount == 0
        assert pos[(addr_bytes(OWNER1), P1)].unclaimed_reward == 5 * E18
        wr = (await conn.execute(select(m.withdrawal_request).order_by(m.withdrawal_request.c.id))).mappings().all()
        by = {(r["address"], r["pool_id"], r["request_id"]): r for r in wr}
        assert by[(addr_bytes(W1), P1, 0)]["status"] == "active"
        assert by[(addr_bytes(W1), P1, 0)]["queued_block"] == 4200
        assert by[(addr_bytes(W2), P2, 0)]["status"] == "claimed"
        changes = {r.change_key for r in (await conn.execute(select(m.state_change))).all()}
        assert any(k.startswith(f"pool:{P1.hex()}:total_stake:") for k in changes)
        assert any(k.startswith(f"pool:{P2.hex()}:commission_rate:") for k in changes)
        assert any("withdrawal_new" in k or ":new:" in k for k in changes)
        dirty = (await conn.execute(text("SELECT count(*) FROM dirty_entity"))).scalar()
        assert dirty == 0
        names = [r.event_name for r in (await conn.execute(select(m.chain_event.c.event_name))).all()]
        assert "StakeDelegated" in names and "EpochChange" in names
    await w.engine.dispose()


@pytest.mark.parametrize(
    "crash_at",
    [
        {"window:after_insert": 2},
        {"window:before_commit": 1},
        {"window:after_commit": 2},
        {"reconcile:pools_before_commit": 1},
    ],
)
async def test_crash_mid_window_restart_identical(db_url: str, pg_server: str, crash_at: dict[str, int]) -> None:
    clean = await full_run(db_url)
    expected = await dump_chain_state(clean.engine)
    await clean.engine.dispose()
    async with make_engine(db_url).begin() as conn:
        for t in reversed(m.metadata.sorted_tables):
            await conn.execute(t.delete())
    crashed = await full_run(db_url, crash_at=crash_at)
    got = await dump_chain_state(crashed.engine)
    await crashed.engine.dispose()
    assert got == expected


async def test_replay_same_windows_is_idempotent(db_url: str) -> None:
    w = await full_run(db_url)
    before = await dump_chain_state(w.engine)
    async with w.engine.begin() as conn:
        base_hash = (await conn.execute(select(m.baseline.c.block_hash))).scalar()
        await conn.execute(text("UPDATE sync_cursor SET last_block = 2995, block_hash = :h"), {"h": base_hash})
    await run_until_idle(w)
    after = await dump_chain_state(w.engine)
    assert after == before
    await w.engine.dispose()


async def test_legacy_withdrawal_in_unlisted_pool(db_url: str) -> None:
    w = await full_run(db_url)
    async with w.engine.connect() as conn:
        pos = (await conn.execute(select(m.position_snapshot).where(
            m.position_snapshot.c.address == addr_bytes(W1), m.position_snapshot.c.pool_id == P3))).mappings().one()
        legacy = (await conn.execute(select(m.withdrawal_request).where(m.withdrawal_request.c.kind == "legacy"))).mappings().all()
    assert pos["classification"] == "withdrawal_only" and pos["effective_stake"] == 0
    assert len(legacy) == 1 and legacy[0]["pool_id"] == P3 and legacy[0]["amount"] == 4 * E18
    assert legacy[0]["status"] == "active" and legacy[0]["unlock_epoch"] == 101
    await w.engine.dispose()


async def test_epoch_consistency_rescan_recovers_missed_epoch_change(db_url: str) -> None:
    chain = scenario()
    w = await make_worker(db_url, chain, reconcile_pools_s=0.001)
    assert await run_until_idle(w) == ["ok"]
    chain.faults.hide_logs_once = {3500}  # a load-balanced node misses the boundary block once
    chain.head = 6000
    await run_until_idle(w)
    async with w.engine.connect() as conn:
        epochs = {r.epoch_number: r.boundary_block for r in (await conn.execute(select(m.epoch))).all()}
        names = {r.event_name for r in (await conn.execute(select(m.chain_event.c.event_name).where(
            m.chain_event.c.block_number == 3500))).all()}
    assert epochs.get(101) == 3500
    assert names == {"EpochChange", "ValidatorReward"}
    assert 101 in w.state.rescanned_epochs
    await w.engine.dispose()
