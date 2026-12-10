"""Retention jobs never delete rows a pending replay, evaluation or delivery still needs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, select, update

from helpers import make_reader, make_settings, run_until_idle
from pharos_store import models as m
from pharos_store import repo
from pharos_store.db import make_engine
from pharos_worker.retention import run_retention
from pharos_worker.worker import Worker
from scenario import P1, W1, scenario

pytestmark = pytest.mark.integration
PENDING_IMPL = bytes.fromhex("cd" * 20)
LATER = datetime.now(UTC) + timedelta(days=40)


async def indexed(db_url: str) -> Worker:
    chain = scenario()
    settings = make_settings(db_url, retention_interval_s=3600)
    worker = Worker(make_engine(db_url), make_reader(chain, settings), settings)
    await worker.gate.startup()
    async with worker.engine.begin() as conn:
        await conn.execute(insert(m.tg_user).values(user_id=10))
        await conn.execute(insert(m.watch_validator).values(user_id=10, pool_id=P1))
        await conn.execute(insert(m.watch_wallet).values(user_id=10, address=bytes.fromhex(W1[2:])))
    await run_until_idle(worker)
    chain.head = 6000
    await run_until_idle(worker)
    return worker


async def counts(worker: Worker) -> dict[str, object]:
    ev, sc, ob = m.chain_event.c, m.state_change.c, m.notification_outbox.c
    async with worker.engine.connect() as conn:
        return {
            "events": sorted(set((await conn.execute(select(ev.block_number))).scalars())),
            "changes": sorted((await conn.execute(select(sc.to_block, sc.evaluated))).tuples().all()),
            "outbox": sorted((await conn.execute(select(ob.status))).scalars()),
        }


async def test_retention_keeps_pending_replay_evaluation_and_delivery_rows(db_url: str) -> None:
    worker = await indexed(db_url)
    try:
        async with worker.engine.begin() as conn:
            assert (await repo.get_cursor(conn))["last_block"] == 5995
            await conn.execute(insert(m.notification_outbox), [
                dict(user_id=10, dedup_key=f"r:{status}", alert_type="epoch_close", payload={}, rendered_html="x",
                     plain_text="x", status=status)
                for status in ("pending", "retry", "sending", "sent", "dead", "suppressed")
            ])
            await conn.execute(insert(m.state_change).values(
                change_key="unevaluated-old", scope="pool", scope_id=P1.hex(), kind="total_stake", to_block=3000,
                old_value={"v": "1"}, new_value={"v": "2"}))
        before = await counts(worker)
        assert before["events"] == [3100, 3500, 4200, 5200, 5300]
        assert any(not evaluated for _, evaluated in before["changes"])

        assert (await run_retention(worker.engine, worker.settings)).chain_event == 0  # nothing old enough yet
        assert await counts(worker) == before

        # A pending replay: the gate closed at an upgrade, and another implementation is still unapproved.
        async with worker.engine.begin() as conn:
            gate = await repo.get_gate(conn)
            await repo.set_gate(conn, gate["implementation"], False, "contract upgraded, verification pending", 4200)
            await repo.upsert_impl(conn, PENDING_IMPL, worker.reader.bundle.sha256, "structurally_ok",
                                   first_seen_block=3500)
        result = await run_retention(worker.engine, worker.settings, now=LATER)
        assert result.protect_block == 3500
        after = await counts(worker)
        assert after["events"] == [3500, 4200, 5200, 5300]
        assert all(block >= 3500 or not evaluated for block, evaluated in after["changes"])
        assert (3000, False) in after["changes"]
        kept = [s for s in before["outbox"] if s not in ("sent", "dead", "suppressed")]
        assert after["outbox"] == kept and set(kept) == {"pending", "retry", "sending"}

        # Once the implementation is approved and the gate reopens, only rows before the cursor go.
        async with worker.engine.begin() as conn:
            await conn.execute(update(m.contract_implementation).where(
                m.contract_implementation.c.address == PENDING_IMPL).values(gate_status="approved"))
            await repo.set_gate(conn, gate["implementation"], True, None, 4200)
        result = await run_retention(worker.engine, worker.settings, now=LATER)
        assert result.protect_block == 5995
        final = await counts(worker)
        assert final["events"] == []
        assert all(block >= 5995 or not evaluated for block, evaluated in final["changes"])
        assert final["outbox"] == kept

        # The worker runs the job at most once per RETENTION_INTERVAL_S.
        assert await worker.maybe_retention(now=LATER) is not None
        assert await worker.maybe_retention(now=LATER) is None
    finally:
        await worker.engine.dispose()


async def test_retention_with_rejected_gate_implementation_keeps_rows_after_upgrade(db_url: str) -> None:
    worker = await indexed(db_url)
    try:
        async with worker.engine.begin() as conn:
            await repo.upsert_impl(conn, PENDING_IMPL, worker.reader.bundle.sha256, "rejected", first_seen_block=4000)
            await conn.execute(update(m.contract_implementation).where(
                m.contract_implementation.c.address == PENDING_IMPL).values(decision="rejected"))
            await repo.set_gate(conn, PENDING_IMPL, False, "implementation rejected by admin", 4000)
        result = await run_retention(worker.engine, worker.settings, now=LATER)
        assert result.protect_block == 4000
        assert (await counts(worker))["events"] == [4200, 5200, 5300]
    finally:
        await worker.engine.dispose()
