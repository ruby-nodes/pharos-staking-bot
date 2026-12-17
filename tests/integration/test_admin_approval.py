"""Admin implementation approval workflow (M3), operator gate alerts (decision 10) and delayed alerts (decision 4)."""

from __future__ import annotations

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, insert, select, text, update
from telegram.constants import ChatType

from helpers import make_reader, make_settings
from pharos_bot.handlers import BotHandlers
from pharos_bot.render import to_plain
from pharos_bot.service import BotService
from pharos_common.logs import hash_user_id
from pharos_store import models as m
from pharos_store import repo
from pharos_store.db import make_engine
from pharos_store.rows import addr_bytes
from pharos_worker.worker import Worker
from scenario import (OTHER_IMPL, P1, P2, THIRD_IMPL, THIRD_UPGRADE_BLOCK, UPGRADE_BLOCK, W1, reupgrade_scenario,
                      upgrade_scenario)

pytestmark = pytest.mark.integration
ADMIN, WATCHER = 900, 10
OTHER = addr_bytes(OTHER_IMPL)
THIRD = addr_bytes(THIRD_IMPL)


async def setup(db_url: str, base_ts: int | None = None, chain=None, clock=time.monotonic, **over):  # noqa: ANN001, ANN201
    chain = chain or upgrade_scenario(base_ts)
    settings = make_settings(db_url, admin_user_ids=[ADMIN], eval_interval_s=0.001, **over)
    worker = Worker(make_engine(db_url), make_reader(chain, settings), settings, clock=clock)
    await worker.gate.startup()
    svc = BotService(worker.engine, make_reader(chain, settings), settings)
    async with worker.engine.begin() as conn:
        await conn.execute(insert(m.tg_user), [{"user_id": ADMIN}, {"user_id": WATCHER}])
        await conn.execute(insert(m.watch_validator), [{"user_id": WATCHER, "pool_id": p} for p in (P1, P2)])
        await conn.execute(insert(m.watch_wallet).values(user_id=WATCHER, address=addr_bytes(W1)))
    return worker, svc, chain


async def close_gate(worker: Worker, chain) -> None:  # noqa: ANN001
    assert await worker.tick() == "ok"
    chain.head = 6000
    assert await worker.tick() == "gate_closed"


def interaction(uid: int = ADMIN, chat_type: str = ChatType.PRIVATE, args: list[str] | None = None):  # noqa: ANN201
    chat = SimpleNamespace(id=uid, type=chat_type, send_message=AsyncMock())
    update_ = SimpleNamespace(effective_chat=chat, effective_user=SimpleNamespace(id=uid), effective_message=None,
                              callback_query=None)
    return update_, SimpleNamespace(args=args or [], user_data={})


def reply(update_) -> str:  # noqa: ANN001
    return to_plain(update_.effective_chat.send_message.call_args.args[0])


async def outbox(engine, user: int | None = None):  # noqa: ANN001, ANN201
    q = select(m.notification_outbox).order_by(m.notification_outbox.c.id)
    if user is not None:
        q = q.where(m.notification_outbox.c.user_id == user)
    async with engine.connect() as conn:
        return (await conn.execute(q)).mappings().all()


async def impl_row(engine):  # noqa: ANN001, ANN201
    return await repo_impl(engine, OTHER)


async def repo_impl(engine, address: bytes):  # noqa: ANN001, ANN201
    async with engine.connect() as conn:
        return await repo.get_impl(conn, address)


async def gate(engine):  # noqa: ANN001, ANN201
    async with engine.connect() as conn:
        return await repo.get_gate(conn)


async def test_admin_approval_reopens_gate_replays_and_notifies_admins(db_url: str) -> None:
    worker, svc, chain = await setup(db_url)
    try:
        await close_gate(worker, chain)
        g = await gate(worker.engine)
        assert (g["is_open"], g["upgrade_block"], g["implementation"]) == (False, UPGRADE_BLOCK, OTHER)
        assert (await impl_row(worker.engine))["gate_status"] == "structurally_ok"  # manual policy (decision 1)
        closed, = await outbox(worker.engine, ADMIN)
        assert closed["dedup_key"] == f"op:{ADMIN}:gate_closed:{OTHER_IMPL.lower()}:{UPGRADE_BLOCK}"
        assert f"/approve_impl {OTHER_IMPL}" in closed["plain_text"]
        assert not [r for r in await outbox(worker.engine, WATCHER) if r["alert_type"] == "operator"]
        assert await worker.tick() == "gate_closed"

        await worker.heartbeat("gate_closed")
        handlers = BotHandlers(svc)
        status_update, status_ctx = interaction()
        await handlers.wrap("status", handlers.status)(status_update, status_ctx)
        text = reply(status_update)
        assert "Admin status" in text and f"Pending implementation: {OTHER_IMPL}" in text
        assert "probe verdict structurally_ok" in text and f"/approve_impl {OTHER_IMPL}" in text
        assert "Worker RPC URLs (by position, breaker): #1 closed" in text

        # Non-admins and group chats get no admin behaviour.
        for args in ([OTHER_IMPL],):
            stranger, ctx = interaction(WATCHER, args=args)
            await handlers.wrap("approve_impl", handlers.approve_impl)(stranger, ctx)
            assert "restricted to configured admins" in reply(stranger)
            group, ctx = interaction(chat_type=ChatType.GROUP, args=args)
            await handlers.wrap("approve_impl", handlers.approve_impl)(group, ctx)
            group.effective_chat.send_message.assert_not_awaited()
        async with worker.engine.connect() as conn:
            assert not (await conn.execute(select(m.implementation_decision))).all()
            assert not (await conn.execute(select(m.admin_audit).where(
                m.admin_audit.c.action != "status"))).all()

        admin, ctx = interaction(args=[OTHER_IMPL.lower()])
        await handlers.wrap("approve_impl", handlers.approve_impl)(admin, ctx)
        assert f"Approval recorded for {OTHER_IMPL}" in reply(admin) and "replays from block 4,500" in reply(admin)
        # The bot records the decision; only the worker changes the allowlist and the gate.
        assert (await impl_row(worker.engine))["gate_status"] == "structurally_ok"
        assert not (await gate(worker.engine))["is_open"]

        assert await worker.tick() == "ok"
        g = await gate(worker.engine)
        row = await impl_row(worker.engine)
        assert g["is_open"] and (row["gate_status"], row["decision"]) == ("approved", "approved")
        assert row["approved_by"] == f"admin:{hash_user_id(ADMIN)}"
        async with worker.engine.connect() as conn:
            cur = await repo.get_cursor(conn)
            replayed = (await conn.execute(select(m.chain_event.c.block_number, m.chain_event.c.implementation).where(
                m.chain_event.c.block_number >= UPGRADE_BLOCK).order_by(m.chain_event.c.block_number))).all()
            audit = (await conn.execute(select(m.admin_audit).where(
                m.admin_audit.c.action == "approve_impl"))).mappings().one()
        assert cur["last_block"] == 5995
        assert [b for b, _ in replayed] == [UPGRADE_BLOCK, 5200, 5300, 5900]
        assert {impl for _, impl in replayed} == {OTHER}
        assert audit["details"]["implementation"] == OTHER_IMPL and audit["admin_hash"] == hash_user_id(ADMIN)
        keys = [r["dedup_key"] for r in await outbox(worker.engine, ADMIN)]
        assert keys == [closed["dedup_key"], f"op:{ADMIN}:gate_reopened:{OTHER.hex()}:{UPGRADE_BLOCK}"]

        before = await outbox(worker.engine)
        assert await worker.tick() == "ok"
        assert await outbox(worker.engine) == before
        again, ctx = interaction(args=[OTHER_IMPL])
        await handlers.wrap("approve_impl", handlers.approve_impl)(again, ctx)
        assert "already approved" in reply(again)
    finally:
        await svc.reader.rpc.aclose()
        await worker.engine.dispose()


async def test_rejection_keeps_gate_closed_and_is_not_overridden_by_config_or_probe(db_url: str) -> None:
    worker, svc, chain = await setup(db_url)
    try:
        await close_gate(worker, chain)
        handlers = BotHandlers(svc)
        admin, ctx = interaction(args=[OTHER_IMPL])
        await handlers.wrap("reject_impl", handlers.reject_impl)(admin, ctx)
        assert "Rejection recorded" in reply(admin)
        assert await worker.tick() == "gate_closed"
        g, row = await gate(worker.engine), await impl_row(worker.engine)
        assert (g["is_open"], g["reason"]) == (False, "implementation rejected by admin")
        assert (row["gate_status"], row["decision"], row["approved_by"]) == ("rejected", "rejected", None)
        rejected = [r for r in await outbox(worker.engine, ADMIN) if r["payload"]["kind"] == "impl_rejected"]
        assert len(rejected) == 1 and "gate stays closed" in rejected[0]["plain_text"]

        # A probe or the configuration seed cannot lift an admin rejection.
        assert await worker.gate.evaluate(OTHER_IMPL, 5995) == "rejected"
        await worker.engine.dispose()
        settings = make_settings(db_url, admin_user_ids=[ADMIN], approved_implementations=f"{chain.impl_at(0)},{OTHER_IMPL}")
        worker = Worker(make_engine(db_url), make_reader(chain, settings), settings)
        await worker.gate.startup()
        assert await worker.tick() == "gate_closed"
        assert (await impl_row(worker.engine))["gate_status"] == "rejected"

        status_update, status_ctx = interaction(args=["status"])
        await handlers.wrap("admin", handlers.admin)(status_update, status_ctx)
        assert "Pending implementations: none" in reply(status_update)
        again, ctx = interaction(args=[OTHER_IMPL])
        await handlers.wrap("reject_impl", handlers.reject_impl)(again, ctx)
        assert "already rejected" in reply(again)

        approve, ctx = interaction(args=[OTHER_IMPL])
        await handlers.wrap("approve_impl", handlers.approve_impl)(approve, ctx)
        assert await worker.tick() == "ok"
        assert (await gate(worker.engine))["is_open"]
        cannot, ctx = interaction(args=[OTHER_IMPL])
        await handlers.wrap("reject_impl", handlers.reject_impl)(cannot, ctx)
        assert "cannot be rejected" in reply(cannot)
    finally:
        await svc.reader.rpc.aclose()
        await worker.engine.dispose()


async def test_rejection_after_a_pending_approval_is_recorded_and_wins(db_url: str) -> None:
    """Review R1: the "already rejected" shortcut must look at the newest recorded decision, not the applied one."""
    worker, svc, chain = await setup(db_url)
    try:
        await close_gate(worker, chain)
        await svc.decide_implementation(ADMIN, OTHER_IMPL, "rejected")
        assert await worker.tick() == "gate_closed"
        assert (await impl_row(worker.engine))["decision"] == "rejected"

        # Admin A approves; before the worker applies it, admin B rejects again.
        assert "Approval recorded" in await svc.decide_implementation(ADMIN, OTHER_IMPL, "approved")
        assert "Rejection recorded" in await svc.decide_implementation(ADMIN, OTHER_IMPL, "rejected")
        # A repeated rejection is now a no-op: the newest recorded decision already is one.
        assert "already rejected" in await svc.decide_implementation(ADMIN, OTHER_IMPL, "rejected")
        async with worker.engine.connect() as conn:
            decisions = (await conn.execute(select(m.implementation_decision.c.decision)
                                            .order_by(m.implementation_decision.c.id))).scalars().all()
        assert decisions == ["rejected", "approved", "rejected"]

        assert await worker.tick() == "gate_closed"
        g, row = await gate(worker.engine), await impl_row(worker.engine)
        assert not g["is_open"] and (row["gate_status"], row["decision"]) == ("rejected", "rejected")
    finally:
        await svc.reader.rpc.aclose()
        await worker.engine.dispose()


async def test_approval_after_a_pending_rejection_is_recorded_and_wins(db_url: str) -> None:
    """Review R1, symmetric case: "already approved" must not hide a newer, not yet applied rejection."""
    worker, svc, chain = await setup(db_url)
    try:
        await close_gate(worker, chain)
        assert "Rejection recorded" in await svc.decide_implementation(ADMIN, OTHER_IMPL, "rejected")
        # Before the worker applies the rejection, a restart with the address in the configuration approves it.
        await worker.engine.dispose()
        settings = make_settings(db_url, admin_user_ids=[ADMIN], approved_implementations=f"{chain.impl_at(0)},{OTHER_IMPL}")
        worker = Worker(make_engine(db_url), make_reader(chain, settings), settings)
        await worker.gate.startup()
        assert (await impl_row(worker.engine))["gate_status"] == "approved"

        assert "Approval recorded" in await svc.decide_implementation(ADMIN, OTHER_IMPL, "approved")
        assert await worker.tick() == "ok"
        g, row = await gate(worker.engine), await impl_row(worker.engine)
        assert g["is_open"] and (row["gate_status"], row["decision"]) == ("approved", "approved")
        assert "already approved" in await svc.decide_implementation(ADMIN, OTHER_IMPL, "approved")
    finally:
        await svc.reader.rpc.aclose()
        await worker.engine.dispose()


async def reject_other(worker: Worker, svc: BotService, chain) -> None:  # noqa: ANN001
    await close_gate(worker, chain)
    text = await svc.decide_implementation(ADMIN, OTHER_IMPL, "rejected")
    assert "Rejection recorded" in text and "keeps checking the proxy" in text and "upgrade block" in text
    assert await worker.tick() == "gate_closed"
    assert (await impl_row(worker.engine))["decision"] == "rejected"


async def events_from(engine, block: int):  # noqa: ANN001, ANN201
    e = m.chain_event.c
    async with engine.connect() as conn:
        return (await conn.execute(select(e.block_number, e.implementation).where(e.block_number >= block)
                                   .order_by(e.block_number, e.log_index))).all()


async def test_rejected_gate_follows_a_later_upgrade_which_can_then_be_approved(db_url: str) -> None:
    """Review R2: after a rejection, a later upgrade is detected, alerted, approvable and replayed from its block."""
    now = [0.0]
    worker, svc, chain = await setup(db_url, chain=reupgrade_scenario(), clock=lambda: now[0])
    try:
        await reject_other(worker, svc, chain)
        before = await outbox(worker.engine, ADMIN)

        chain.head = 7000  # the proxy is upgraded again, to THIRD_IMPL at block 6500
        now[0] += 3600
        assert await worker.tick() == "gate_closed"
        g, third = await gate(worker.engine), await repo_impl(worker.engine, THIRD)
        assert (g["implementation"], g["is_open"], g["upgrade_block"]) == (THIRD, False, THIRD_UPGRADE_BLOCK)
        assert third is not None and (third["gate_status"], third["first_seen_block"]) == (
            "structurally_ok", THIRD_UPGRADE_BLOCK)  # probed; manual policy keeps the gate closed
        assert (await impl_row(worker.engine))["gate_status"] == "rejected"
        async with worker.engine.connect() as conn:
            assert (await repo.get_cursor(conn))["last_block"] == THIRD_UPGRADE_BLOCK - 1
        assert await events_from(worker.engine, UPGRADE_BLOCK) == []  # nothing from the rejected period
        new = (await outbox(worker.engine, ADMIN))[len(before):]
        assert [r["dedup_key"] for r in new] == [f"op:{ADMIN}:gate_closed:{THIRD_IMPL.lower()}:{THIRD_UPGRADE_BLOCK}"]
        assert f"/approve_impl {THIRD_IMPL}" in new[0]["plain_text"] and OTHER_IMPL in new[0]["plain_text"]

        # Further ticks change nothing and alert nobody again.
        rows = await outbox(worker.engine)
        now[0] += 3600
        assert await worker.tick() == "gate_closed"
        assert await outbox(worker.engine) == rows

        reply_ = await svc.decide_implementation(ADMIN, THIRD_IMPL, "approved")
        assert f"Approval recorded for {THIRD_IMPL}" in reply_ and f"replays from block {THIRD_UPGRADE_BLOCK:,}" in reply_
        assert await worker.tick() == "ok"
        g = await gate(worker.engine)
        assert (g["implementation"], g["is_open"]) == (THIRD, True)
        async with worker.engine.connect() as conn:
            assert (await repo.get_cursor(conn))["last_block"] == 6995
            epochs = (await conn.execute(select(m.epoch.c.epoch_number))).scalars().all()
            p2 = (await conn.execute(select(m.pool_snapshot).where(m.pool_snapshot.c.pool_id == P2))).mappings().one()
        assert await events_from(worker.engine, UPGRADE_BLOCK) == [(THIRD_UPGRADE_BLOCK, THIRD), (6600, THIRD)]
        assert 102 not in epochs  # the epoch re-scan does not ingest events of the rejected period either
        # Entities are re-read after the skipped period: the commission change at block 5300 is picked up.
        assert p2["commission_rate"] == 1000 and p2["as_of_block"] >= THIRD_UPGRADE_BLOCK
        keys = [r["dedup_key"] for r in await outbox(worker.engine, ADMIN)]
        assert keys[-1] == f"op:{ADMIN}:gate_reopened:{THIRD.hex()}:{THIRD_UPGRADE_BLOCK}"
    finally:
        await svc.reader.rpc.aclose()
        await worker.engine.dispose()


async def test_rejected_gate_reopens_on_a_later_upgrade_with_auto_structural(db_url: str) -> None:
    worker, svc, chain = await setup(db_url, chain=reupgrade_scenario())
    try:
        await reject_other(worker, svc, chain)
        await worker.engine.dispose()
        settings = make_settings(db_url, admin_user_ids=[ADMIN], eval_interval_s=0.001, upgrade_policy="auto_structural")
        worker = Worker(make_engine(db_url), make_reader(chain, settings), settings)
        await worker.gate.startup()
        chain.head = 7000
        assert await worker.tick() == "ok"
        g, third = await gate(worker.engine), await repo_impl(worker.engine, THIRD)
        assert (g["implementation"], g["is_open"], g["upgrade_block"]) == (THIRD, True, THIRD_UPGRADE_BLOCK)
        assert (third["gate_status"], third["approved_by"]) == ("approved", "auto_structural")
        assert (await impl_row(worker.engine))["gate_status"] == "rejected"
        assert await events_from(worker.engine, UPGRADE_BLOCK) == [(THIRD_UPGRADE_BLOCK, THIRD), (6600, THIRD)]
        keys = [r["dedup_key"] for r in await outbox(worker.engine, ADMIN)]
        assert keys[-2:] == [f"op:{ADMIN}:gate_closed:{THIRD_IMPL.lower()}:{THIRD_UPGRADE_BLOCK}",
                             f"op:{ADMIN}:gate_reopened:{THIRD.hex()}:{THIRD_UPGRADE_BLOCK}"]
    finally:
        await svc.reader.rpc.aclose()
        await worker.engine.dispose()


async def test_rejected_gate_watch_retries_after_an_rpc_failure_without_state_change(db_url: str) -> None:
    now = [0.0]
    worker, svc, chain = await setup(db_url, chain=reupgrade_scenario(), clock=lambda: now[0])
    try:
        await reject_other(worker, svc, chain)
        chain.head = 7000
        now[0] += 3600
        state = (await gate(worker.engine), await outbox(worker.engine))
        chain.faults.blocked = True
        await worker.follow_rejected_implementation(6995)
        chain.faults.blocked = False
        await worker.follow_rejected_implementation(6995)  # not due yet: the next check waits for the interval
        assert (await gate(worker.engine), await outbox(worker.engine)) == state
        assert await repo_impl(worker.engine, THIRD) is None
        now[0] += 3600
        await worker.follow_rejected_implementation(6995)
        assert (await gate(worker.engine))["implementation"] == THIRD
    finally:
        await svc.reader.rpc.aclose()
        await worker.engine.dispose()


@pytest.mark.parametrize("arg,message", [
    ("0x1234", "0x followed by 40 hexadecimal characters"),
    (OTHER_IMPL[2:], "0x followed by 40 hexadecimal characters"),
    ("0x" + "ab" * 19 + "<b", "0x followed by 40 hexadecimal characters"),
    ("0x" + OTHER_IMPL[2:].swapcase(), "checksum"),
    ("0x" + "cd" * 20, "has not seen this implementation"),
])
async def test_admin_command_arguments_are_validated(db_url: str, arg: str, message: str) -> None:
    worker, svc, chain = await setup(db_url)
    try:
        await close_gate(worker, chain)
        handlers = BotHandlers(svc)
        admin, ctx = interaction(args=[arg])
        await handlers.wrap("approve_impl", handlers.approve_impl)(admin, ctx)
        assert message in reply(admin)
        usage, ctx = interaction(args=[])
        await handlers.wrap("reject_impl", handlers.reject_impl)(usage, ctx)
        assert "Usage: /reject_impl" in reply(usage)
        async with worker.engine.connect() as conn:
            assert not (await conn.execute(select(m.implementation_decision))).all()
    finally:
        await svc.reader.rpc.aclose()
        await worker.engine.dispose()


async def test_alerts_held_by_gate_older_than_max_age_become_one_summary(db_url: str) -> None:
    """Decision 4: stale alerts are dropped and summarised once per user; fresh ones are delivered."""
    worker, svc, chain = await setup(db_url, base_ts=int(time.time()) - 6000, max_alert_age_s=300)
    try:
        await close_gate(worker, chain)
        async with worker.engine.connect() as conn:
            held = (await conn.execute(select(m.state_change.c.id).where(~m.state_change.c.evaluated))).all()
        assert held  # changes reconciled before the upgrade wait for the gate
        assert not [r for r in await outbox(worker.engine, WATCHER) if r["alert_type"] != "wallet_discovery"]
        await svc.decide_implementation(ADMIN, OTHER_IMPL, "approved")
        assert await worker.tick() == "ok"
        assert await worker.tick() == "ok"

        rows = await outbox(worker.engine, WATCHER)
        summary = [r for r in rows if r["alert_type"] == "delayed_changes"]
        alerts = [r for r in rows if r["alert_type"] not in ("delayed_changes", "wallet_discovery")]
        assert len(summary) == 1 and summary[0]["dedup_key"].startswith(f"dl:{WATCHER}:")
        assert "while monitoring was paused" in summary[0]["plain_text"] and "/positions" in summary[0]["plain_text"]
        assert "older than 5 min" in summary[0]["plain_text"]
        assert len(alerts) == 1 and alerts[0]["dedup_key"].startswith(f"sd:{WATCHER}:")
        assert "total stake 1,030 PROS → 1,230 PROS" in alerts[0]["plain_text"]
        async with worker.engine.connect() as conn:
            fresh = set((await conn.execute(select(m.state_change.c.id).where(
                m.state_change.c.to_block == 5995))).scalars())
            digest = (await conn.execute(select(m.epoch_digest).where(
                m.epoch_digest.c.epoch_number == 101))).mappings().one()
        assert set(alerts[0]["payload"]["change_ids"]) <= fresh
        assert set(summary[0]["payload"]["change_ids"]).isdisjoint(fresh)
        assert digest["status"] == "skipped" and "MAX_ALERT_AGE_S" in digest["detail"]
        assert not [r for r in rows if r["alert_type"] == "epoch_close"]

        # Re-evaluation and a later stale change in the same pause create no further summary.
        async with worker.engine.begin() as conn:
            await conn.execute(update(m.state_change).values(evaluated=False))
            await conn.execute(insert(m.state_change).values(
                change_key="late-stale", scope="pool", scope_id=P2.hex(), kind="derived_status", to_block=5995,
                old_value={"v": "active"}, new_value={"v": "inactive"},
                block_time=func.now() - text("interval '1 hour'"),
            ))
        assert await worker.tick() == "ok"
        assert await outbox(worker.engine, WATCHER) == rows
    finally:
        await svc.reader.rpc.aclose()
        await worker.engine.dispose()
