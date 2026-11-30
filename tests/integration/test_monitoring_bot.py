from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import func, insert, select, update as sql_update
from telegram.constants import ChatType
from telegram.ext import ChatMemberHandler

from helpers import make_reader, make_settings
from pharos_bot import handlers as bot_handlers
from pharos_bot.handlers import BotHandlers
from pharos_bot.render import to_plain
from pharos_bot.service import BotService
from pharos_common.logs import hash_user_id
from pharos_store import models as m
from pharos_store.db import make_engine
from pharos_worker.alerts import evaluate_changes
from scenario import E18, OWNER1, P1, W1, W2, scenario

pytestmark = pytest.mark.integration
UID = 777


@pytest.fixture
async def monitoring(db_url):
    chain = scenario()
    settings = make_settings(db_url, admin_user_ids=[UID])
    svc = BotService(make_engine(db_url), make_reader(chain, settings), settings)
    try:
        yield svc, chain
    finally:
        await svc.reader.rpc.aclose()
        await svc.engine.dispose()


def interaction(uid=UID, chat_type=ChatType.PRIVATE):
    chat = SimpleNamespace(id=uid, type=chat_type, send_message=AsyncMock())
    chat.send_message.return_value = SimpleNamespace(message_id=123)
    update = SimpleNamespace(effective_chat=chat, effective_user=SimpleNamespace(id=uid),
                             effective_message=None, callback_query=None)
    return update, SimpleNamespace(args=[], user_data={})


def callback(update, data):
    update.callback_query = SimpleNamespace(data=data, answer=AsyncMock())


def reply(update, text, message_id=123):
    update.effective_message = SimpleNamespace(text=text, reply_to_message=SimpleNamespace(message_id=message_id))


async def test_alert_toggle_and_typed_reply_require_owner_and_private_chat(monitoring):
    svc, _ = monitoring
    await svc.ensure_user(UID)
    await svc.watch(UID, P1)
    # Existing M1 wallets get the same defaults as watches added through the bot.
    async with svc.engine.begin() as conn:
        await conn.execute(insert(m.watch_wallet).values(user_id=UID, address=bytes.fromhex(W1[2:]), label="cold"))
    handlers = BotHandlers(svc)
    update, context = interaction()
    await handlers.alerts(update, context)
    rows = await svc.alerts(UID)
    assert {r["alert_type"] for r in rows} == {
        "validator_stake", "validator_status", "position_change", "epoch_close",
    }
    stake = next(r for r in rows if r["alert_type"] == "validator_stake")
    assert (stake["enabled"], stake["abs_wei"], stake["bps"]) == (True, None, 100)
    markup = update.effective_chat.send_message.call_args.kwargs["reply_markup"]
    buttons = {b.callback_data for row in markup.inline_keyboard for b in row}
    toggle, edit = f"at:{stake['id']}", f"ae:{stake['id']}"
    assert {toggle, edit} <= buttons
    dispatch = handlers.wrap("callback", handlers.callback)
    for other in (interaction(UID + 1), interaction(chat_type=ChatType.GROUP)):
        callback(other[0], toggle)
        await dispatch(*other)
        callback(other[0], edit)
        await dispatch(*other)
        assert not other[1].user_data
    assert (await svc.alerts(UID)) == rows

    callback(update, toggle)
    await handlers.callback(update, context)
    callback(update, edit)
    await handlers.callback(update, context)
    assert "12.5 PROS" in update.effective_chat.send_message.call_args.args[0]
    reply(update, "1.25 PROS", message_id=124)
    await handlers.alert_reply(update, context)
    reply(update, "1e3 PROS")
    await handlers.wrap("alert_reply", handlers.alert_reply)(update, context)
    current = next(r for r in await svc.alerts(UID) if r["id"] == stake["id"])
    assert (current["enabled"], current["abs_wei"], current["bps"]) == (False, None, 100)
    reply(update, "1.000000000000000001 PROS")
    await handlers.alert_reply(update, context)
    assert "1.000000000000000001 PROS" in to_plain(update.effective_chat.send_message.call_args.args[0])
    current = next(r for r in await svc.alerts(UID) if r["id"] == stake["id"])
    assert (current["enabled"], current["abs_wei"], current["bps"]) == (False, 10**18 + 1, None)

    await handlers.callback(update, context)
    reply(update, "250 bps")
    await handlers.alert_reply(update, context)
    current = next(r for r in await svc.alerts(UID) if r["id"] == stake["id"])
    assert (current["enabled"], current["abs_wei"], current["bps"]) == (False, None, 250)
    await svc.unwatch(UID, P1)
    await dispatch(update, context)
    assert not any(r["id"] == stake["id"] for r in await svc.alerts(UID))


async def test_delegator_pages_keep_the_pin_and_distinguish_zero_from_unavailable(monitoring, monkeypatch):
    svc, chain = monitoring
    async with svc.engine.begin() as conn:
        await conn.execute(insert(m.gate_state).values(
            implementation=bytes.fromhex(chain.impl_at(0)[2:]), is_open=True,
        ))
    chain.base.pools[P1].delegators = [OWNER1, W2, W1]
    position = chain.base.positions[(P1, W1)]
    position.pending_amount = 7 * E18
    position.can_activate = True
    monkeypatch.setattr(bot_handlers, "PER_PAGE", 2)
    handlers = BotHandlers(svc)
    update, context = interaction()
    context.args = ["0x" + P1.hex()]
    chat = update.effective_chat
    chain.faults.revert_keys.add("getPoolDelegators")
    await handlers.delegators(update, context)
    assert "Delegator list unavailable" in to_plain(chat.send_message.call_args.args[0])
    assert not context.user_data
    chain.faults.revert_keys.clear()
    await handlers.delegators(update, context)
    first = to_plain(chat.send_message.call_args.args[0])
    assert "as of block 2,995" in first
    assert "withdrawal-only" in first
    assert f"{W2} — 0 PROS" in first and W1 not in first
    markup = chat.send_message.call_args.kwargs["reply_markup"]
    next_page = markup.inline_keyboard[0][0].callback_data
    assert len(next_page.encode()) <= 64
    stranger, stranger_ctx = interaction(UID + 1)
    callback(stranger, next_page)
    await handlers.wrap("callback", handlers.callback)(stranger, stranger_ctx)
    assert "expired" in to_plain(stranger.effective_chat.send_message.call_args.args[0])

    chain.head = 3200  # W1's stake is higher at the new head.
    callback(update, next_page)
    await handlers.callback(update, context)
    second = to_plain(chat.send_message.call_args.args[0])
    assert "as of block 2,995" in second and f"{W1} — 107 PROS" in second
    chain.faults.revert_keys.add("getPendingStakeInfo")
    await handlers.callback(update, context)
    assert f"{W1} — unavailable" in to_plain(chat.send_message.call_args.args[0])

    # The reader may retry at a lower block. That result cannot be mixed into this page.
    chain.faults.revert_keys.clear()
    chain.faults.unknown_block_above = 2990
    await handlers.callback(update, context)
    assert "unavailable" in to_plain(chat.send_message.call_args.args[0]).lower()
    assert W1 not in to_plain(chat.send_message.call_args.args[0])
    chain.faults.unknown_block_above = None
    async with svc.engine.begin() as conn:
        await conn.execute(sql_update(m.gate_state).values(is_open=False))
    await handlers.callback(update, context)
    assert "verification pending" in to_plain(chat.send_message.call_args.args[0])


async def test_admin_status_audits_authorized_access_and_counts_only_active_outbox(monitoring):
    svc, chain = monitoring
    await svc.ensure_user(UID)
    now = datetime.now(UTC)
    async with svc.engine.begin() as conn:
        await conn.execute(insert(m.gate_state).values(
            implementation=bytes.fromhex(chain.impl_at(0)[2:]), is_open=False, reason="verification pending",
        ))
        await conn.execute(insert(m.sync_cursor).values(name="logs", last_block=2985, block_hash=b"\x01" * 32,
                                                        block_timestamp=now - timedelta(minutes=3)))
        await conn.execute(insert(m.component_heartbeat).values(component="worker", details={
            "head": 3000, "finalized": 2995, "lag_blocks": 10, "breaker": "open", "state": "rpc_unavailable",
            "rpc_ok_at": (now - timedelta(minutes=30)).isoformat(), "rpc_requests": 42, "rpc_rate_limited": 3,
        }))
        await conn.execute(insert(m.notification_outbox), [
            dict(user_id=UID, dedup_key=f"test:{status}", alert_type="epoch_close", payload={},
                 rendered_html="", plain_text="", status=status, created_at=now - timedelta(minutes=age))
            for status, age in [("pending", 15), ("sending", 7), ("retry", 12), ("sent", 30), ("dead", 60)]
        ])
    handlers = BotHandlers(svc)
    dispatch = handlers.wrap("admin", handlers.admin)
    stranger, stranger_ctx = interaction(UID + 1)
    stranger_ctx.args = ["status"]
    await dispatch(stranger, stranger_ctx)
    denied = to_plain(stranger.effective_chat.send_message.call_args.args[0])
    assert "admin" in denied.lower() and "Outbox" not in denied
    group, group_ctx = interaction(chat_type=ChatType.GROUP)
    group_ctx.args = ["status"]
    await dispatch(group, group_ctx)
    group.effective_chat.send_message.assert_not_awaited()
    async with svc.engine.connect() as conn:
        assert not (await conn.execute(select(m.admin_audit))).all()

    update, context = interaction()
    context.args = ["status"]
    await dispatch(update, context)
    text = to_plain(update.effective_chat.send_message.call_args.args[0])
    assert "Indexed block: 2,985" in text and "Lag: 10 blocks" in text
    assert "Upgrade gate: closed (verification pending)" in text and "RPC: unavailable" in text
    assert "Outbox backlog: 3" in text and "15 min ago" in text
    async with svc.engine.connect() as conn:
        audit = (await conn.execute(select(m.admin_audit))).mappings().one()
    assert (audit["admin_hash"], audit["action"]) == (hash_user_id(UID), "status")


def membership(status, uid=UID, chat_type=ChatType.PRIVATE):
    chat = SimpleNamespace(id=uid, type=chat_type)
    return SimpleNamespace(my_chat_member=SimpleNamespace(chat=chat, new_chat_member=SimpleNamespace(status=status)),
                           effective_chat=chat), SimpleNamespace(args=[], user_data={})


async def test_blocked_user_resumes_alerts_after_interaction_or_unblock(monitoring):
    svc, _ = monitoring
    await svc.ensure_user(UID)
    await svc.watch(UID, P1)
    async with svc.engine.begin() as conn:
        # As the outbox records a Telegram 403, together with the row it suppressed.
        await conn.execute(sql_update(m.tg_user).values(blocked_at=func.now()))
        await conn.execute(insert(m.notification_outbox).values(
            user_id=UID, dedup_key="old", alert_type="validator_stake", payload={}, rendered_html="old",
            plain_text="old", status="suppressed", last_error="telegram_forbidden",
        ))
    handlers = BotHandlers(svc)
    changes = iter(range(1, 100))
    seen = 0

    async def alerted() -> bool:
        """Evaluate a new stake change on the watched pool; return whether it was enqueued for the user."""
        nonlocal seen
        n = next(changes)
        q = m.notification_outbox
        async with svc.engine.begin() as conn:
            await conn.execute(insert(m.state_change).values(
                change_key=f"stake:{n}", scope="pool", scope_id=P1.hex(), kind="total_stake",
                old_value={"v": str(100 * n)}, new_value={"v": str(200 * n)}, to_block=2995,
            ))
            await evaluate_changes(conn, 2995, 100, lambda: None)
            count = (await conn.execute(select(func.count()).select_from(q).where(
                q.c.user_id == UID, q.c.status == "pending"))).scalar_one()
        new, seen = count - seen, count
        return new == 1

    async def blocked_at():
        async with svc.engine.connect() as conn:
            return (await conn.execute(select(m.tg_user.c.blocked_at).where(m.tg_user.c.user_id == UID))).scalar_one()

    assert not await alerted()
    group, group_ctx = interaction(chat_type=ChatType.GROUP)
    await handlers.wrap("help", handlers.help)(group, group_ctx)
    assert await blocked_at() is not None and not await alerted()
    await handlers.wrap("help", handlers.help)(*interaction())
    assert await blocked_at() is None and await alerted()

    await handlers.my_chat_member(*membership("kicked"))
    first = await blocked_at()
    assert first is not None and not await alerted()
    await handlers.my_chat_member(*membership("kicked"))
    await handlers.my_chat_member(*membership("member", chat_type=ChatType.GROUP))
    assert await blocked_at() == first
    await handlers.my_chat_member(*membership("member"))
    assert await blocked_at() is None and await alerted()

    await handlers.my_chat_member(*membership("kicked", uid=UID + 1))
    await handlers.my_chat_member(*membership("member", uid=UID + 2))
    async with svc.engine.connect() as conn:
        assert (await conn.execute(select(m.tg_user.c.user_id))).scalars().all() == [UID]
        old = (await conn.execute(select(m.notification_outbox.c.status).where(
            m.notification_outbox.c.dedup_key == "old"))).scalar_one()
    assert old == "suppressed"

    app = SimpleNamespace(add_handler=Mock())
    handlers.register(app)
    registered = [c.args[0] for c in app.add_handler.call_args_list]
    assert any(isinstance(h, ChatMemberHandler) and h.chat_member_types == ChatMemberHandler.MY_CHAT_MEMBER
               and h.callback == handlers.my_chat_member for h in registered)
