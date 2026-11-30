from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import delete, insert, select, update

from fakechain import FakePool, pool_id
from helpers import make_reader, make_settings
from pharos_bot.render import TG_LIMIT
from pharos_store import models as m, repo
from pharos_store.db import make_engine
from pharos_store.rows import addr_bytes
from pharos_worker.worker import CrashPoint, Worker
from scenario import E18, OWNER1, P1, P2, P3, W1, scenario

pytestmark = pytest.mark.integration
WALLET = addr_bytes(W1)
SID = f"{WALLET.hex()}:{P1.hex()}"


async def setup(db_url, **over):
    chain = scenario()
    settings = make_settings(db_url, **over)
    worker = Worker(make_engine(db_url), make_reader(chain, settings), settings)
    await worker.gate.startup()
    return worker, chain


async def watch(worker, users):
    async with worker.engine.begin() as conn:
        for user in users:
            await conn.execute(insert(m.tg_user).values(user_id=user))
            await conn.execute(insert(m.watch_validator), [
                {"user_id": user, "pool_id": P1}, {"user_id": user, "pool_id": P2},
            ])
            await conn.execute(insert(m.watch_wallet).values(user_id=user, address=WALLET))


async def outbox(worker, alert_type=None):
    stmt = select(m.notification_outbox).order_by(m.notification_outbox.c.id)
    if alert_type is not None:
        stmt = stmt.where(m.notification_outbox.c.alert_type == alert_type)
    async with worker.engine.connect() as conn:
        return (await conn.execute(stmt)).mappings().all()


def crash_at(expected):
    def crash(point):
        if point == expected:
            raise CrashPoint(point)
    return crash


async def test_rules_group_exact_thresholds_and_transactional_replay(db_url):
    worker, chain = await setup(db_url)
    try:
        await watch(worker, (1, 2, 3, 4))
        assert await worker.tick() == "ok"
        async with worker.engine.begin() as conn:
            await conn.execute(insert(m.alert_subscription), [
                dict(user_id=user, scope_type="pool", scope_id=P1, alert_type="validator_stake",
                     enabled=enabled, abs_wei=absolute, bps=bps)
                for user, enabled, absolute, bps in [
                    (2, True, 1, None), (3, True, None, 50), (4, False, None, 0),
                ]
            ])
            big = 10**65
            facts = [
                ("pool", P1.hex(), "total_stake", 10_001, 10_101),   # 100 wei, just below 100 bps
                ("pool", P2.hex(), "total_stake", big, big * 101 // 100),  # exact default threshold
                ("position", SID, "effective_stake", 10_000, 9_900),
                ("position", SID, "pending_amount", 0, 1),
                ("position", SID, "unclaimed_reward", 5, 5000),     # not an alert
                ("pool", P1.hex(), "derived_status", "active", "pending_exit"),
                ("pool", P2.hex(), "derived_status", "active", None),
                ("withdrawal", SID, "withdrawal_new", None, {"request_id": "0", "amount": "5"}),
                ("withdrawal", SID, "withdrawal_claimable", None, {"request_id": "0", "amount": "5"}),
            ]
            await conn.execute(insert(m.state_change), [
                dict(change_key=str(i), scope=scope, scope_id=key, kind=kind, to_block=2995,
                     old_value={"v": str(old) if isinstance(old, int) else old},
                     new_value={"v": str(new) if isinstance(new, int) else new})
                for i, (scope, key, kind, old, new) in enumerate(facts)
            ])
            await repo.set_gate(conn, addr_bytes(chain.impl_at(2995)), False, "test")
        await worker.maybe_monitor()
        assert not await outbox(worker)
        async with worker.engine.begin() as conn:
            await repo.set_gate(conn, addr_bytes(chain.impl_at(2995)), True, None)
        chain.mutate(2995, lambda s: setattr(s, "paused", True))
        await worker.maybe_monitor()
        assert not await outbox(worker)
        chain.mutate(2995, lambda s: setattr(s, "paused", False))
        worker.crash_hook = crash_at("alerts:before_commit")
        with pytest.raises(CrashPoint):
            await worker.maybe_monitor()
        assert not await outbox(worker)
        async with worker.engine.connect() as conn:
            assert not any((await conn.execute(select(m.state_change.c.evaluated))).scalars())
        worker.crash_hook = lambda _: None
        await worker.maybe_monitor()
        rows = await outbox(worker)
        groups = {r["user_id"]: r for r in rows if r["dedup_key"].startswith("sd:")}
        assert len(rows) == 8 and len(groups) == 4
        assert set(groups[2]["payload"]["change_ids"]) == set(groups[3]["payload"]["change_ids"])
        assert set(groups[1]["payload"]["change_ids"]) == set(groups[4]["payload"]["change_ids"])
        assert len(groups[1]["payload"]["change_ids"]) == 5 and len(groups[2]["payload"]["change_ids"]) == 6
        assert "new withdrawal detected" in groups[1]["plain_text"]
        assert "withdrawal became claimable" in groups[1]["plain_text"]
        assert "reward" not in "\n".join(r["plain_text"] for r in rows)
        assert {r["dedup_key"] for r in rows if r["alert_type"] == "validator_status"} == {
            f"vs:{u}:{P1.hex()}:2995" for u in range(1, 5)
        }

        async with worker.engine.begin() as conn:
            assert all((await conn.execute(select(m.state_change.c.evaluated))).scalars())
            await conn.execute(update(m.state_change).values(evaluated=False))
        await worker.maybe_monitor()  # interval has not elapsed
        async with worker.engine.connect() as conn:
            assert not any((await conn.execute(select(m.state_change.c.evaluated))).scalars())
        worker.state.last_eval = None  # restart: no in-memory state is needed for deduplication
        await worker.maybe_monitor()
        assert await outbox(worker) == rows
    finally:
        await worker.engine.dispose()


async def test_boundary_digest_reads_not_cursor_snapshots_and_is_atomic(db_url):
    worker, chain = await setup(db_url)
    try:
        await watch(worker, (10, 11))
        async with worker.engine.begin() as conn:
            await conn.execute(insert(m.alert_subscription).values(
                user_id=11, scope_type="user", scope_id=b"", alert_type="epoch_close", enabled=False,
            ))
        assert await worker.tick() == "ok"
        assert not await outbox(worker, "epoch_close")  # no baseline-lookback digest
        chain.head = 6000
        worker.crash_hook = crash_at("digest:before_commit")
        with pytest.raises(CrashPoint):
            await worker.tick()
        assert not await outbox(worker, "epoch_close")
        async with worker.engine.connect() as conn:
            assert (await conn.execute(select(m.epoch_digest))).first() is None
            assert (await repo.get_cursor(conn))["last_block"] == 5995
        worker.crash_hook = lambda _: None
        assert await worker.tick() == "ok"
        row, = await outbox(worker, "epoch_close")
        assert row["dedup_key"] == "ec:10:101"
        result = row["payload"]
        assert result["boundary_block"] == 3500
        assert result["validators"]["0x" + P1.hex()]["stake"] == str(1050 * E18)
        assert result["validators"]["0x" + P2.hex()]["commission"] == "800"
        assert result["validators"]["0x" + P2.hex()]["pending_epoch"] == "102"
        assert result["wallets"]["0x" + WALLET.hex()] == {
            "effective_stake": str(157 * E18),
            "unclaimed_rewards": str(E18 + E18 // 3),
            "claimable_withdrawals": str(4 * E18),
        }
        assert "pending commission 10.00% from epoch 102" in row["plain_text"]
        assert "Estimated next boundary" in row["plain_text"]
        assert "ValidatorReward" not in row["plain_text"]
        assert await worker.tick() == "ok"
        assert await outbox(worker, "epoch_close") == [row]
    finally:
        await worker.engine.dispose()


async def test_digest_waits_for_exact_reads_then_reports_unavailable(db_url):
    worker, chain = await setup(db_url, digest_max_wait_s=900)
    try:
        await watch(worker, (10,))
        assert await worker.tick() == "ok"
        chain.faults.revert_keys.add("getDelegatorReward")
        chain.head = 4300
        assert await worker.tick() == "ok"
        assert not await outbox(worker, "epoch_close")
        async with worker.engine.begin() as conn:
            await conn.execute(update(m.epoch).where(m.epoch.c.epoch_number == 101)
                               .values(recorded_at=m.epoch.c.recorded_at - timedelta(seconds=901)))
            # Keep the watch eligible while simulating time passing since the boundary was recorded.
            for table in (m.watch_wallet, m.watch_validator):
                await conn.execute(update(table).values(created_at=table.c.created_at - timedelta(seconds=902)))
        assert await worker.tick() == "ok"
        row, = await outbox(worker, "epoch_close")
        assert row["payload"]["validators"]["0x" + P1.hex()]["stake"] == str(1050 * E18)
        assert row["payload"]["wallets"]["0x" + WALLET.hex()]["unclaimed_rewards"] is None
        assert "unclaimed rewards unavailable" in row["plain_text"]
    finally:
        await worker.engine.dispose()


async def test_digest_retries_instead_of_accepting_reads_from_a_lower_block(db_url, monkeypatch):
    worker, chain = await setup(db_url)
    try:
        await watch(worker, (10,))
        assert await worker.tick() == "ok"
        chain.head = 4300
        read_at = worker.reader.read_many

        async def fallback(calls, block, expected_impl=None):
            if block == 3500 and any(call.fn.key == "getValidator" for call in calls):
                block = 3100
            return await read_at(calls, block, expected_impl)

        with monkeypatch.context() as patch:
            patch.setattr(worker.reader, "read_many", fallback)
            assert await worker.tick() == "ok"
            assert not await outbox(worker, "epoch_close")
        assert await worker.tick() == "ok"
        row, = await outbox(worker, "epoch_close")
        assert row["payload"]["validators"]["0x" + P2.hex()]["pending_epoch"] == "102"
        assert row["payload"]["boundary_block"] == 3500
    finally:
        await worker.engine.dispose()


async def test_alert_and_digest_pages_keep_primary_keys_and_replay_atomically(db_url):
    worker, chain = await setup(db_url, max_watch_validators=50)
    pools = [pool_id(i) for i in range(100, 150)]
    for pid in pools:
        chain.base.pools[pid] = FakePool(pid, "Fixture", OWNER1, total_stake=10**30)
    try:
        async with worker.engine.begin() as conn:
            await conn.execute(insert(m.tg_user).values(user_id=42))
            await conn.execute(insert(m.watch_validator), [{"user_id": 42, "pool_id": p} for p in pools])
        assert await worker.tick() == "ok"
        async with worker.engine.begin() as conn:
            await conn.execute(insert(m.state_change), [
                dict(change_key=p.hex(), scope="pool", scope_id=p.hex(), kind="total_stake", to_block=2995,
                     old_value={"v": str(10**30)}, new_value={"v": str(2 * 10**30)})
                for p in pools
            ])
            max_id = (await conn.execute(select(m.state_change.c.id).order_by(m.state_change.c.id.desc()).limit(1))).scalar_one()
        chain.head = 4000
        assert await worker.tick() == "ok"
        before = await outbox(worker)
        for key in (f"sd:42:{max_id}", "ec:42:101"):
            pages = [r for r in before if r["dedup_key"] == key or r["dedup_key"].startswith(key + ":p")]
            assert len(pages) >= 2
            assert [r["dedup_key"] for r in pages] == [key] + [f"{key}:p{n}" for n in range(2, len(pages) + 1)]
            assert [r["payload"]["page"] for r in pages] == list(range(1, len(pages) + 1))
            assert all(len(r["rendered_html"]) <= TG_LIMIT and len(r["plain_text"]) <= TG_LIMIT for r in pages)
            assert sum(r["plain_text"].count("Validator 0x") for r in pages) == len(pools)
            assert all("PROS" in r["plain_text"] for r in pages)
        async with worker.engine.begin() as conn:
            await conn.execute(update(m.state_change).values(evaluated=False))
            await conn.execute(delete(m.epoch_digest))
        worker.state.last_eval = None
        assert await worker.tick() == "ok"
        assert await outbox(worker) == before
    finally:
        await worker.engine.dispose()


async def test_reconciled_withdrawal_queue_and_epoch_claimability(db_url):
    worker, chain = await setup(db_url, eval_interval_s=0.001)
    try:
        await watch(worker, (10,))
        assert await worker.tick() == "ok"
        chain.head = 4300
        assert await worker.tick() == "ok"
        chain.mutate(4800, lambda s: setattr(s, "epoch", 104))
        chain.add_log("EpochChange", 4800, epochNumber=104, blockNumber=4800, timestamp=chain.base_ts + 4800,
                      totalStake=0, activeValidators=[P1, P2])
        chain.head = 4900
        assert await worker.tick() == "ok"
        assert await worker.tick() == "ok"
        async with worker.engine.connect() as conn:
            kinds = (await conn.execute(select(m.state_change.c.kind).where(
                m.state_change.c.scope_id == SID, m.state_change.c.scope == "withdrawal",
            ).order_by(m.state_change.c.id))).scalars().all()
            assert kinds == ["withdrawal_new", "withdrawal_claimable"]
        plain = "\n".join(r["plain_text"] for r in await outbox(worker) if r["dedup_key"].startswith("sd:"))
        assert plain.count("new withdrawal detected (20 PROS)") == 1
        assert plain.count("withdrawal became claimable (20 PROS)") == 1
        _, latest = await outbox(worker, "epoch_close")
        assert latest["payload"]["wallets"]["0x" + WALLET.hex()]["claimable_withdrawals"] == str(24 * E18)
    finally:
        await worker.engine.dispose()


async def test_first_reconcile_of_a_tracked_position_is_a_silent_withdrawal_baseline(db_url):
    worker, chain = await setup(db_url, eval_interval_s=0.001)
    w = m.withdrawal_request
    try:
        assert await worker.tick() == "ok"
        chain.head = 4300
        assert await worker.tick() == "ok"
        async with worker.engine.connect() as conn:
            # The queue log pre-creates the request although the wallet is not tracked yet.
            queued = (await conn.execute(select(w.c.kind, w.c.request_id, w.c.queued_block, w.c.claimable)
                                         .where(w.c.address == WALLET))).all()
            assert queued == [("v5", 0, 4200, None)]
            assert not (await conn.execute(select(m.position_snapshot).where(
                m.position_snapshot.c.address == WALLET))).all()
        await watch(worker, (10,))
        async with worker.engine.begin() as conn:
            await repo.mark_dirty(conn, "wallet", [WALLET], (await repo.get_cursor(conn))["last_block"])
        assert await worker.tick() == "ok"
        async with worker.engine.connect() as conn:
            stored = (await conn.execute(select(w.c.kind, w.c.pool_id, w.c.request_id, w.c.claimable)
                                         .where(w.c.address == WALLET).order_by(w.c.kind))).all()
            assert stored == [("legacy", P3, 0, True), ("v5", P1, 0, False)]
            assert not (await conn.execute(select(m.state_change.c.kind).where(
                m.state_change.c.scope == "withdrawal"))).all()
        early = "\n".join(r["plain_text"] for r in await outbox(worker))
        assert "new withdrawal detected" not in early and "withdrawal became claimable" not in early

        def queue_more(s):  # noqa: ANN001
            s.positions[(P1, W1)].stake -= 5 * E18
            s.positions[(P1, W1)].principal -= 5 * E18
            s.positions[(P1, W1)].v5[1] = (5 * E18, 5 * E18, 0, 105)
            s.pools[P1].total_stake -= 5 * E18

        chain.mutate(4400, queue_more)
        chain.add_log("StakeUndelegated", 4400, delegator=W1, poolId=P1, amount=5 * E18, unlockEpoch=105)
        chain.add_log("WithdrawalQueuedV5", 4400, user=W1, poolId=P1, requestId=1, stakeAmount=5 * E18, amount=5 * E18,
                      principalAmount=5 * E18, rewardAmount=0, unlockEpoch=105)
        chain.head = 4500
        assert await worker.tick() == "ok"
        assert await worker.tick() == "ok"
        chain.mutate(4800, lambda s: setattr(s, "epoch", 104))
        chain.add_log("EpochChange", 4800, epochNumber=104, blockNumber=4800, timestamp=chain.base_ts + 4800,
                      totalStake=0, activeValidators=[P1, P2])
        chain.head = 4900
        assert await worker.tick() == "ok"
        assert await worker.tick() == "ok"
        async with worker.engine.connect() as conn:
            kinds = (await conn.execute(select(m.state_change.c.kind).where(
                m.state_change.c.scope == "withdrawal").order_by(m.state_change.c.id))).scalars().all()
            assert kinds == ["withdrawal_new", "withdrawal_claimable"]
        plain = "\n".join(r["plain_text"] for r in await outbox(worker) if r["dedup_key"].startswith("sd:"))
        assert plain.count("new withdrawal detected") == 1
        assert plain.count("new withdrawal detected (5 PROS)") == 1
        assert plain.count("withdrawal became claimable") == 1
        assert plain.count("withdrawal became claimable (20 PROS)") == 1
    finally:
        await worker.engine.dispose()
