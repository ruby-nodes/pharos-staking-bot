from __future__ import annotations

import asyncio
import contextlib
import socket
from collections import defaultdict, deque
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import timedelta
from urllib.parse import parse_qs

import httpx
import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.engine import RowMapping
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine
from telegram import Bot
from telegram.request import HTTPXRequest

from helpers import make_reader, make_settings
from pharos_bot import main as bot_main
from pharos_bot.outbox import OutboxSender
from pharos_store import models as m
from pharos_store.db import make_engine
from pharos_store.models import notification_outbox as queue
from pharos_store.models import tg_user
from pharos_worker.worker import Worker
from scenario import P1, scenario

pytestmark = pytest.mark.integration
PARSE_ERROR = "Bad Request: can't parse entities: Unsupported start tag"


@dataclass
class FakeTelegram:
    bot_id = {"id": 100, "is_bot": True, "first_name": "Fake"}
    now: float = 0.0
    calls: list[tuple[float, int, str, str | None]] = field(default_factory=list)
    errors: deque[tuple[int, str] | httpx.TransportError] = field(default_factory=deque)

    def request(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/getMe"):
            return httpx.Response(200, json={"ok": True, "result": self.bot_id})
        assert request.url.path.endswith("/sendMessage")
        form = parse_qs(request.content.decode())
        chat = int(form["chat_id"][0])
        text = form["text"][0]
        self.calls.append((self.now, chat, text, form.get("parse_mode", [None])[0]))
        if self.errors:
            error = self.errors.popleft()
            if isinstance(error, httpx.TransportError):
                raise error
            code, description = error
            payload = {"ok": False, "description": description}
            if code == 429:
                payload["parameters"] = {"retry_after": 4}
            return httpx.Response(code, json=payload)
        return httpx.Response(200, json={"ok": True, "result": {
            "message_id": len(self.calls), "date": 1, "chat": {"id": chat, "type": "private"}, "text": text,
        }})

    async def drive(self, sender: OutboxSender, calls: int) -> None:
        for _ in range(calls * 4 + 10):
            if len(self.calls) == calls:
                return
            self.now += await sender.dispatch_once()
        pytest.fail(f"expected {calls} Telegram calls, got {len(self.calls)}")


@pytest.fixture
async def delivery(db_url: str) -> AsyncIterator[tuple[AsyncEngine, FakeTelegram, OutboxSender]]:
    engine = make_engine(db_url)
    fake = FakeTelegram()
    options = {"transport": httpx.MockTransport(fake.request), "trust_env": False}
    try:
        async with Bot("100:fake", request=HTTPXRequest(httpx_kwargs=options),
                       get_updates_request=HTTPXRequest(httpx_kwargs=options)) as bot:
            sender = OutboxSender(engine, bot, make_settings(db_url, outbox_max_attempts=2),
                                  clock=lambda: fake.now)
            yield engine, fake, sender
    finally:
        await engine.dispose()


async def enqueue(engine: AsyncEngine, chats: list[int]) -> None:
    async with engine.begin() as conn:
        await conn.execute(insert(tg_user), [{"user_id": chat} for chat in sorted(set(chats))])
        await conn.execute(insert(queue), [
            {"user_id": chat, "dedup_key": str(i), "alert_type": "wallet_discovery", "payload": {},
             "rendered_html": f"<b>notice {i}</b>", "plain_text": f"notice {i}"}
            for i, chat in enumerate(chats)
        ])


async def rows(engine: AsyncEngine) -> list[RowMapping]:
    async with engine.connect() as conn:
        return list((await conn.execute(select(queue).order_by(queue.c.id))).mappings())


async def make_due(engine: AsyncEngine) -> None:
    async with engine.begin() as conn:
        await conn.execute(update(queue).where(queue.c.status == "retry").values(not_before=func.now()))


async def test_epoch_digest_goes_from_worker_to_telegram_once(db_url: str, delivery) -> None:
    engine, fake, sender = delivery
    settings = make_settings(db_url)
    chain = scenario()
    reader = make_reader(chain, settings)
    try:
        worker = Worker(engine, reader, settings)
        await worker.gate.startup()
        async with engine.begin() as conn:
            await conn.execute(insert(tg_user).values(user_id=42))
            await conn.execute(insert(m.watch_validator).values(user_id=42, pool_id=P1))
            await conn.execute(insert(m.alert_subscription).values(
                user_id=42, scope_type="pool", scope_id=P1, alert_type="validator_stake", enabled=False,
            ))
        assert await worker.tick() == "ok"
        assert not await rows(engine)
        chain.head = 3600
        assert await worker.tick() == "ok"
        await fake.drive(sender, 1)
        assert fake.calls[0][1] == 42
        assert "Epoch 101 close" in fake.calls[0][2]
        assert await worker.tick() == "ok"
        fake.now += await sender.dispatch_once()
        await sender.dispatch_once()
        assert len(fake.calls) == 1
        row, = await rows(engine)
        assert (row["dedup_key"], row["status"], row["telegram_message_id"]) == ("ec:42:101", "sent", 1)
    finally:
        await reader.rpc.aclose()


async def test_rate_limits_with_1000_messages(delivery) -> None:
    engine, fake, sender = delivery
    # Repeat the same chat at the head of the queue, so sorting by age alone would
    # starve the other chats or claim rows before the chat limiter allowed a send.
    await enqueue(engine, [chat for chat in range(1, 21) for _ in range(50)])
    await fake.drive(sender, 1)
    assert sum(row["status"] == "pending" for row in await rows(engine)) == 999
    await fake.drive(sender, 1000)

    times = [call[0] for call in fake.calls]
    assert all(later - earlier >= 0.04 - 1e-10 for earlier, later in zip(times, times[1:]))
    per_chat = defaultdict(list)
    for when, chat, _, _ in fake.calls:
        per_chat[chat].append(when)
    assert len(per_chat) == 20
    for times in per_chat.values():
        assert len(times) == 50
        assert all(later - earlier >= 1 - 1e-10 for earlier, later in zip(times, times[1:]))
    assert fake.now < 51
    saved = await rows(engine)
    assert all(row["status"] == "sent" and row["sent_at"] and row["lease_until"] is None for row in saved)
    assert {row["telegram_message_id"] for row in saved} == set(range(1, 1001))


async def test_429_delays_next_send_and_does_not_claim_early(delivery) -> None:
    engine, fake, sender = delivery
    await enqueue(engine, [1, 2])
    fake.errors.append((429, "Too Many Requests"))
    assert await sender.dispatch_once() == 4
    first, second = await rows(engine)
    assert first["status"] == "retry" and first["lease_until"] is None
    assert first["not_before"] >= first["created_at"] + timedelta(seconds=4)
    fake.now += 3
    assert await sender.dispatch_once() == 1
    unchanged = (await rows(engine))[1]
    assert unchanged == second and unchanged["attempts"] == 0
    await fake.drive(sender, 2)
    assert fake.calls[1][0:2] == (4, 2)
    await make_due(engine)
    await fake.drive(sender, 3)
    assert fake.calls[2][1] == 1
    assert (await rows(engine))[0]["attempts"] == 2


async def test_parse_fallback_persists_across_restart_and_only_happens_once(delivery) -> None:
    engine, fake, sender = delivery
    await enqueue(engine, [1, 2, 3])
    fake.errors.extend([(400, PARSE_ERROR), (400, "Bad Request: chat not found"), (400, PARSE_ERROR)])
    await fake.drive(sender, 3)
    saved = await rows(engine)
    assert [row["status"] for row in saved] == ["retry", "dead", "retry"]
    assert [row["plain_only"] for row in saved] == [True, False, True]
    fake.now += 1
    restarted = OutboxSender(engine, sender.bot, sender.settings, clock=lambda: fake.now)
    await fake.drive(restarted, 4)
    fake.errors.append((400, PARSE_ERROR))
    await fake.drive(restarted, 5)
    assert fake.calls[3][2:] == ("notice 0", None)
    assert fake.calls[4][2:] == ("notice 2", None)
    saved = await rows(engine)
    assert [(row["status"], row["attempts"]) for row in saved] == [("sent", 2), ("dead", 1), ("dead", 2)]


async def test_5xx_and_network_errors_back_off_then_die(delivery) -> None:
    engine, fake, sender = delivery
    settings = sender.settings.model_copy(update={"outbox_max_attempts": 3})
    sender = OutboxSender(engine, sender.bot, settings, clock=lambda: fake.now)
    await enqueue(engine, [1])
    fake.errors.extend([(503, "Service Unavailable"), httpx.ReadTimeout("fake network timeout"),
                        (502, "Bad Gateway")])
    await fake.drive(sender, 1)
    row = (await rows(engine))[0]
    assert row["status"] == "retry" and row["last_error"] == "telegram_network"
    assert row["not_before"] >= row["created_at"] + timedelta(seconds=1)
    await make_due(engine)
    due = (await rows(engine))[0]["not_before"]
    await fake.drive(sender, 2)
    row = (await rows(engine))[0]
    assert row["status"] == "retry" and row["not_before"] >= due + timedelta(seconds=2)
    await make_due(engine)
    await fake.drive(sender, 3)
    row = (await rows(engine))[0]
    assert (row["status"], row["attempts"], row["lease_until"]) == ("dead", 3, None)


async def test_403_marks_user_and_suppresses_existing_and_future_rows(delivery) -> None:
    engine, fake, sender = delivery
    await enqueue(engine, [1, 1, 2])
    fake.errors.append((403, "Forbidden: bot was blocked by the user"))
    await fake.drive(sender, 2)
    async with engine.begin() as conn:
        assert (await conn.execute(select(tg_user.c.blocked_at).where(tg_user.c.user_id == 1))).scalar_one()
        await conn.execute(insert(queue).values(
            user_id=1, dedup_key="later", alert_type="wallet_discovery", payload={},
            rendered_html="later", plain_text="later", not_before=func.now() + timedelta(days=1),
        ))
    fake.now += 0.1
    await sender.dispatch_once()
    assert [row["status"] for row in await rows(engine)] == ["suppressed", "suppressed", "sent", "suppressed"]
    assert [call[1] for call in fake.calls] == [1, 2]


async def test_skip_locked_expiry_and_stale_owner_cannot_finish_or_block(delivery) -> None:
    engine, fake, sender = delivery
    await enqueue(engine, [1, 2, 2])
    first, second, sibling = await rows(engine)
    async with engine.begin() as conn:
        await conn.execute(select(queue.c.id).where(queue.c.id == first["id"]).with_for_update())
        old = await asyncio.wait_for(sender._claim(()), timeout=2)
        assert old is not None and old["id"] == second["id"]
        assert await sender._claim(()) is None  # No second active lease for the same chat.

    async with engine.begin() as conn:
        await conn.execute(update(queue).where(queue.c.id == first["id"])
                           .values(not_before=func.now() + timedelta(days=1)))
        await conn.execute(update(queue).where(queue.c.id == second["id"])
                           .values(lease_until=func.now() - timedelta(seconds=1)))
    await sender._finish(old, status="sent", telegram_message_id=99)
    assert (await rows(engine))[1]["status"] == "sending"
    fresh = await sender._claim(())
    assert fresh is not None and fresh["id"] == old["id"] and fresh["attempts"] == 2
    await sender._finish(old, status="sent", telegram_message_id=99)
    await sender._finish(old, status="suppressed", block=True)
    async with engine.connect() as conn:
        assert (await conn.execute(select(tg_user.c.blocked_at).where(tg_user.c.user_id == 2))).scalar_one() is None
    assert (await rows(engine))[1] == fresh
    await sender._deliver(fresh, timeout=1)
    _, completed, untouched = await rows(engine)
    assert (completed["status"], completed["telegram_message_id"]) == ("sent", 1)
    assert untouched == sibling and [call[1] for call in fake.calls] == [2]


async def test_concurrent_claims_only_lease_one_row_per_chat(delivery) -> None:
    engine, _, sender = delivery
    await enqueue(engine, [1, 1])
    claims = await asyncio.gather(sender._claim(()), sender._claim(()))
    assert sum(row is not None for row in claims) == 1
    assert sorted(row["status"] for row in await rows(engine)) == ["pending", "sending"]


async def test_exhausted_expired_lease_is_not_sent(delivery) -> None:
    engine, fake, sender = delivery
    await enqueue(engine, [1])
    async with engine.begin() as conn:
        await conn.execute(update(queue).values(status="sending", attempts=2,
                                               lease_until=func.now() - timedelta(seconds=1)))
    await sender.dispatch_once()
    assert (await rows(engine))[0]["status"] == "dead"
    assert not fake.calls


class FlakyEngine:
    """Raise unwrapped driver errors on the next transactions, then use the real engine."""

    def __init__(self, engine: AsyncEngine, errors: list[BaseException]) -> None:
        self.engine = engine
        self.errors = deque(errors)

    @contextlib.asynccontextmanager
    async def begin(self) -> AsyncIterator[AsyncConnection]:
        if self.errors:
            raise self.errors.popleft()
        async with self.engine.begin() as conn:
            yield conn


async def test_run_survives_unwrapped_database_errors_and_delivers_after_recovery(delivery) -> None:
    engine, fake, sender = delivery
    await enqueue(engine, [1])
    flaky = FlakyEngine(engine, [ConnectionRefusedError(111, "refused"),
                                 socket.gaierror(-2, "Name or service not known"), TimeoutError()])
    settings = sender.settings.model_copy(update={"outbox_poll_s": 0.01})
    task = asyncio.create_task(OutboxSender(flaky, sender.bot, settings).run())  # type: ignore[arg-type]
    try:
        for _ in range(200):
            if fake.calls or task.done():
                break
            await asyncio.sleep(0.01)
        assert not task.done()
        assert not flaky.errors and [call[1] for call in fake.calls] == [1]
        for _ in range(200):
            if (await rows(engine))[0]["status"] == "sent":
                break
            await asyncio.sleep(0.01)
        assert (await rows(engine))[0]["status"] == "sent"
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
    assert task.cancelled()


async def test_bot_heartbeat_stops_after_outbox_sender_finishes(monkeypatch) -> None:
    monkeypatch.setattr(bot_main, "HEARTBEAT_S", 0.01)
    beats: list[tuple[bool, str | None]] = []

    class Service:
        async def heartbeat(self, ok: bool, error: str | None = None) -> None:
            beats.append((ok, error))

    stop = asyncio.Event()
    sender = asyncio.create_task(stop.wait())
    beat = asyncio.create_task(bot_main.beat(Service(), sender))  # type: ignore[arg-type]
    await asyncio.sleep(0.05)
    assert beats and set(beats) == {(True, None)} and not beat.done()
    stop.set()
    await asyncio.wait_for(beat, timeout=1)
    count = len(beats)
    assert beats[-1] == (False, "outbox_sender_stopped")
    await asyncio.sleep(0.05)
    assert len(beats) == count  # No fresh beat after the sender finished.
