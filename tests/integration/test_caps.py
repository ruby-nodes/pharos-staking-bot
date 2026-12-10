"""Decision 7: per-user caps (20 validators, 10 wallets by default) and the per-user discovery cooldown."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from fakechain import address, pool_id
from helpers import make_reader, make_settings
from pharos_bot.handlers import BotHandlers
from pharos_bot.render import to_plain
from pharos_bot.service import BotService
from pharos_store import models as m
from pharos_store.db import make_engine
from scenario import scenario

pytestmark = pytest.mark.integration
UID = 777


@pytest.fixture
async def svc(db_url: str):  # noqa: ANN201
    chain = scenario()
    clock = [0.0]
    settings = make_settings(db_url)
    service = BotService(make_engine(db_url), make_reader(chain, settings), settings, clock=lambda: clock[0])
    service.test_clock = clock  # type: ignore[attr-defined]
    try:
        yield service
    finally:
        await service.reader.rpc.aclose()
        await service.engine.dispose()


def interaction(args: list[str]):  # noqa: ANN201
    chat = SimpleNamespace(id=UID, type="private", send_message=AsyncMock())
    update = SimpleNamespace(effective_chat=chat, effective_user=SimpleNamespace(id=UID), effective_message=None,
                             callback_query=None)
    return update, SimpleNamespace(args=args, user_data={})


def replies(update) -> list[str]:  # noqa: ANN001
    return [to_plain(c.args[0]) for c in update.effective_chat.send_message.call_args_list]


async def count(svc: BotService, table) -> int:  # noqa: ANN001
    async with svc.engine.connect() as conn:
        return (await conn.execute(select(func.count()).select_from(table).where(table.c.user_id == UID))).scalar_one()


def test_defaults_match_decision_7() -> None:
    s = make_settings("postgresql+asyncpg://unused/unused")
    assert (s.max_watch_validators, s.max_watch_wallets, s.discovery_cooldown_s) == (20, 10, 30)


async def test_concurrent_adds_cannot_exceed_caps(svc: BotService) -> None:
    await svc.ensure_user(UID)
    results = await asyncio.gather(*(svc.watch(UID, pool_id(1000 + i)) for i in range(25)))
    assert results.count("added") == 20 and results.count("cap") == 5
    assert await count(svc, m.watch_validator) == 20
    results = await asyncio.gather(*(svc.add_wallet(UID, bytes.fromhex(address(500 + i)[2:]), None) for i in range(15)))
    assert results.count("added") == 10 and results.count("cap") == 5
    assert await count(svc, m.watch_wallet) == 10


async def test_over_cap_commands_explain_and_change_nothing(svc: BotService) -> None:
    await svc.ensure_user(UID)
    for i in range(20):
        assert await svc.watch(UID, pool_id(1000 + i)) == "added"
    for i in range(10):
        assert await svc.add_wallet(UID, bytes.fromhex(address(500 + i)[2:]), None) == "added"
    handlers = BotHandlers(svc)
    before = (await count(svc, m.watch_validator), await count(svc, m.watch_wallet),
              await count(svc, m.wallet_pool_manual), await count(svc, m.alert_subscription))
    requests = svc.reader.rpc.stats.requests

    update, _ = interaction([])
    await handlers._watch(update, UID, pool_id(2000))
    assert "watchlist is full (20 validators)" in replies(update)[-1]
    update, ctx = interaction(["add", address(900), "new"])
    await handlers.wrap("wallet", handlers.wallet)(update, ctx)
    assert replies(update) == ["You can track up to 10 wallets. Remove one first."]
    update, ctx = interaction([address(901), "0x" + pool_id(1).hex()])
    await handlers.wrap("addpool", handlers.addpool)(update, ctx)
    assert replies(update) == ["You can track up to 10 wallets. Remove one first."]

    after = (await count(svc, m.watch_validator), await count(svc, m.watch_wallet),
             await count(svc, m.wallet_pool_manual), await count(svc, m.alert_subscription))
    assert after == before and svc.reader.rpc.stats.requests == requests  # no discovery was attempted

    # Re-adding an already tracked wallet is not over the cap.
    update, ctx = interaction(["add", address(500), "relabel"])
    await handlers.wrap("wallet", handlers.wallet)(update, ctx)
    assert replies(update)[0].startswith("Wallet already tracked")


async def test_discovery_cooldown_is_per_user_and_expires(svc: BotService) -> None:
    handlers = BotHandlers(svc)
    first, ctx = interaction(["add", address(1)])
    await handlers.wrap("wallet", handlers.wallet)(first, ctx)
    assert "rate-limited" not in " ".join(replies(first))
    second, ctx = interaction(["add", address(2)])
    await handlers.wrap("wallet", handlers.wallet)(second, ctx)
    assert replies(second) == ["Wallet added. Discovering positions…",
                               "Discovery is rate-limited; try again in 31 s."]
    assert await count(svc, m.watch_wallet) == 2
    assert await svc.run_discovery(UID + 1, bytes.fromhex(address(3)[2:])) != "Discovery is rate-limited; try again in 31 s."
    svc.test_clock[0] += 30  # type: ignore[attr-defined]
    third, ctx = interaction(["add", address(2)])
    await handlers.wrap("wallet", handlers.wallet)(third, ctx)
    assert "rate-limited" not in " ".join(replies(third))
