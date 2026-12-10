"""Operator alerts to admins through the outbox (decision 10): deduplicated and rate-limited."""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import func, insert, select, update

from helpers import make_reader, make_settings
from pharos_store import models as m
from pharos_store.db import make_engine
from pharos_worker.worker import Worker
from scenario import scenario

pytestmark = pytest.mark.integration
ADMIN, OTHER_ADMIN, BLOCKED_ADMIN, USER = 900, 901, 902, 10


async def setup(db_url: str, **over):  # noqa: ANN201
    chain = scenario()
    clock = [1000.0]
    over.setdefault("admin_user_ids", [ADMIN, OTHER_ADMIN, BLOCKED_ADMIN])
    settings = make_settings(db_url, **over)
    worker = Worker(make_engine(db_url), make_reader(chain, settings), settings, clock=lambda: clock[0])
    await worker.gate.startup()
    async with worker.engine.begin() as conn:
        # OTHER_ADMIN never started the bot, so Telegram cannot deliver to them.
        await conn.execute(insert(m.tg_user), [{"user_id": ADMIN}, {"user_id": USER}])
        await conn.execute(insert(m.tg_user).values(user_id=BLOCKED_ADMIN, blocked_at=func.now()))
    assert await worker.tick() == "ok"
    return worker, chain, clock


async def operator_rows(worker: Worker):  # noqa: ANN201
    q = m.notification_outbox
    async with worker.engine.connect() as conn:
        return (await conn.execute(select(q).where(q.c.alert_type == "operator").order_by(q.c.id))).mappings().all()


async def test_lag_alert_goes_to_reachable_admins_once_per_interval(db_url: str) -> None:
    worker, chain, _ = await setup(db_url)
    try:
        assert await worker.check_operator() == []
        cursor_time = chain.base_ts + 2995
        worker.state.head_time = worker.state.head_time.fromtimestamp(cursor_time + 601, worker.state.head_time.tzinfo)
        assert await worker.check_operator() == ["lag"]
        row, = await operator_rows(worker)
        assert row["user_id"] == ADMIN and row["payload"]["kind"] == "lag"
        assert "about 10 min behind" in row["plain_text"]
        assert await worker.check_operator() == []  # rate-limited
        worker.operator.clock = lambda: 10**10  # a later interval
        async with worker.engine.begin() as conn:
            await conn.execute(update(m.notification_outbox).values(
                created_at=m.notification_outbox.c.created_at - timedelta(hours=2)))
        assert await worker.check_operator() == ["lag"]
        assert len(await operator_rows(worker)) == 2

        # A closed gate is reported by its own alert; lag is not repeated while it is closed.
        async with worker.engine.begin() as conn:
            await conn.execute(update(m.gate_state).values(is_open=False))
            await conn.execute(update(m.notification_outbox).values(
                created_at=m.notification_outbox.c.created_at - timedelta(hours=2)))
        worker.operator.clock = lambda: 2 * 10**10
        assert await worker.check_operator() == []
    finally:
        await worker.engine.dispose()


async def test_rpc_unavailable_alert_after_threshold(db_url: str) -> None:
    worker, chain, clock = await setup(db_url)
    try:
        chain.faults.blocked = True
        assert await worker.tick() == "rpc_unavailable"
        clock[0] += 299
        assert await worker.tick() == "rpc_unavailable"
        assert await worker.check_operator() == []
        clock[0] += 2
        assert await worker.check_operator() == ["rpc_unavailable"]
        row, = await operator_rows(worker)
        assert "No configured RPC URL has answered the worker for 5 min" in row["plain_text"]
        assert "http" not in row["plain_text"]  # RPC URLs may contain keys
        chain.faults.blocked = False
        assert await worker.tick() == "ok" and worker.state.rpc_down_since is None
    finally:
        await worker.engine.dispose()


async def test_outbox_backlog_and_failures_exclude_operator_rows(db_url: str) -> None:
    worker, _, _ = await setup(db_url, operator_outbox_dead_alert=3)
    q = m.notification_outbox
    try:
        async with worker.engine.begin() as conn:
            await conn.execute(insert(q).values(
                user_id=ADMIN, dedup_key="op-old", alert_type="operator", payload={"kind": "x"}, rendered_html="x",
                plain_text="x", created_at=func.now() - timedelta(hours=1)))
            await conn.execute(insert(q), [
                dict(user_id=USER, dedup_key=f"dead-{i}", alert_type="epoch_close", payload={}, rendered_html="d",
                     plain_text="d", status="dead") for i in range(2)])
        assert await worker.check_operator() == []
        async with worker.engine.begin() as conn:
            await conn.execute(insert(q).values(
                user_id=USER, dedup_key="dead-2", alert_type="epoch_close", payload={}, rendered_html="d",
                plain_text="d", status="dead"))
            await conn.execute(insert(q).values(
                user_id=USER, dedup_key="stuck", alert_type="epoch_close", payload={}, rendered_html="s",
                plain_text="s", status="retry", created_at=func.now() - timedelta(minutes=11)))
        assert sorted(await worker.check_operator()) == ["outbox_backlog", "outbox_failures"]
        rows = [r for r in await operator_rows(worker) if r["dedup_key"] != "op-old"]
        assert {r["payload"]["kind"] for r in rows} == {"outbox_backlog", "outbox_failures"}
        assert all(r["user_id"] == ADMIN for r in rows)
        assert await worker.check_operator() == []
    finally:
        await worker.engine.dispose()


async def test_no_admins_no_operator_rows(db_url: str) -> None:
    worker, chain, clock = await setup(db_url, admin_user_ids=[])
    try:
        chain.faults.blocked = True
        await worker.tick()
        clock[0] += 10_000
        assert await worker.check_operator() == []
        assert not await operator_rows(worker)
    finally:
        await worker.engine.dispose()


async def test_worker_metrics_report_lag_gate_rpc_and_outbox(db_url: str) -> None:
    from pharos_common.metrics import Metrics

    chain = scenario()
    settings = make_settings(db_url, metrics_port=9999)
    metrics = Metrics()
    worker = Worker(make_engine(db_url), make_reader(chain, settings), settings, metrics=metrics)
    await worker.gate.startup()
    try:
        assert await worker.tick() == "ok"
        async with worker.engine.begin() as conn:
            await conn.execute(insert(m.tg_user).values(user_id=USER))
            await conn.execute(insert(m.notification_outbox).values(
                user_id=USER, dedup_key="x", alert_type="epoch_close", payload={}, rendered_html="x", plain_text="x"))
        chain.head = 3010
        await worker.heartbeat("ok")
        text = metrics.render()
        assert "pharos_indexed_block 2995" in text and "pharos_chain_head_block 3000" in text
        assert "pharos_indexing_lag_blocks 5" in text and "pharos_indexing_lag_seconds 5" in text
        assert "pharos_gate_open 1" in text and 'pharos_rpc_breaker_state{url="0"} 0' in text
        assert 'pharos_outbox_rows{status="pending"} 1' in text and 'pharos_outbox_rows{status="sent"} 0' in text
        assert "fake-rpc" not in text
    finally:
        await worker.engine.dispose()
