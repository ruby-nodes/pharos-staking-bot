"""Bot views end to end against PostgreSQL and the fake RPC, including the RPC-blocked case (exit criterion 3)."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, select, update

from fakechain import FakeChain
from helpers import make_reader, make_settings, run_until_idle
from pharos_bot import views
from pharos_bot.handlers import HELP_TEXT, START_TEXT
from pharos_bot.render import to_plain
from pharos_bot.service import BotService
from pharos_chain.discovery import DiscoveryResult
from pharos_chain.results import Unavailable
from pharos_store import models as m
from pharos_store import repo
from pharos_store.db import make_engine
from pharos_store.rows import addr_bytes
from pharos_worker.worker import Worker
from scenario import OWNER1, P1, P2, P3, W1, W2, scenario

pytestmark = pytest.mark.integration
UID = 777
ZEROISH = re.compile(r"(?<!last known )(?<![\d.,])0 PROS|No positions found|— empty|\(empty\)")


async def indexed(db_url: str) -> tuple[FakeChain, Worker]:
    chain = scenario()
    s = make_settings(db_url)
    w = Worker(make_engine(db_url), make_reader(chain, s), s)
    await w.gate.startup()
    async with w.engine.begin() as conn:
        await conn.execute(insert(m.tg_user).values(user_id=1))
        await conn.execute(insert(m.watch_wallet).values(user_id=1, address=addr_bytes(W1)))
    await run_until_idle(w)
    chain.head = 6000
    await run_until_idle(w)
    await w.heartbeat("ok")
    return chain, w


def bot_service(db_url: str, chain: FakeChain, **over) -> BotService:  # noqa: ANN001
    s = make_settings(db_url, discovery_cooldown_s=0, refresh_cooldown_s=0, **over)
    return BotService(make_engine(db_url), make_reader(chain, s), s)


async def render_all(svc: BotService, address: bytes) -> dict[str, str]:
    ctx = await svc.context()
    out: dict[str, str] = {}
    rows = await svc.list_validators()
    out["validators"] = views.validators_list(rows, ctx, None, 0)
    snap = await svc.validator_snapshot(P1)
    out["validator"] = views.validator_view(snap, 1, ctx)
    async with svc.engine.connect() as conn:
        last = await repo.latest_event_epoch(conn)
    out["epoch"] = views.epoch_view(ctx, last)
    wr, bt = await svc.read_wallet(UID, address)
    out["positions"] = views.positions_view("0x" + address.hex(), None, wr, bt, ctx, {}, await svc.last_discovery(address))
    res = await svc.run_discovery(UID, address)
    if isinstance(res, tuple):
        out["discovery"] = views.discovery_view(res[0], res[1], ctx, {})
    else:
        out["discovery"] = f"Positions could not be read ({getattr(res, 'kind', res)})"
    cur, base, impl = await svc.status_data()
    out["status"] = views.status_view(ctx, cur, base, svc.reader.rpc.breaker.state, impl)
    refresh = await svc.refresh_validator(UID, P1)
    out["refresh"] = refresh if isinstance(refresh, str) else views.validator_view(refresh, 1, ctx, refreshed=True)
    return out


async def test_rpc_blocked_fresh_database_every_view_unavailable(db_url: str) -> None:
    chain = scenario()
    chain.faults.blocked = True
    svc = bot_service(db_url, chain)
    await svc.ensure_user(UID)
    await svc.add_manual_pool(UID, addr_bytes(W1), P1)
    out = await render_all(svc, addr_bytes(W1))
    for name, text in out.items():
        plain = to_plain(text)
        assert "unavailable" in plain.lower() or "could not be read" in plain.lower(), (name, plain)
        assert not ZEROISH.search(plain), (name, plain)
    await svc.engine.dispose()


async def test_rpc_blocked_after_indexing_shows_unavailable_not_zero(db_url: str) -> None:
    chain, w = await indexed(db_url)
    async with w.engine.begin() as conn:
        old = (datetime.now(UTC) - timedelta(minutes=30)).isoformat()
        await conn.execute(update(m.component_heartbeat).where(m.component_heartbeat.c.component == "worker")
                           .values(details={"rpc_ok_at": old, "breaker": "open"}))
    await w.engine.dispose()
    chain.faults.blocked = True
    svc = bot_service(db_url, chain)
    await svc.ensure_user(UID)
    await svc.add_manual_pool(UID, addr_bytes(W2), P2)
    out = await render_all(svc, addr_bytes(W2))
    for name, text in out.items():
        plain = to_plain(text)
        assert "unavailable" in plain.lower() or "could not be read" in plain.lower(), (name, plain)
        assert not ZEROISH.search(plain), (name, plain)
    assert "last known" in to_plain(out["validator"])
    await svc.engine.dispose()


async def test_discovery_and_positions_with_healthy_rpc(db_url: str) -> None:
    chain, w = await indexed(db_url)
    await w.engine.dispose()
    svc = bot_service(db_url, chain)
    await svc.ensure_user(UID)
    assert await svc.add_wallet(UID, addr_bytes(W2), "cold") == "added"
    res = await svc.run_discovery(UID, addr_bytes(W2))
    assert isinstance(res, tuple)
    result: DiscoveryResult = res[0]
    assert result.all_ok
    assert result.sources["s1"].pools == set()  # V5-only: user validators miss it
    assert P2 not in result.sources["s2"].pools  # claimed in the scenario at block 5200
    ctx = await svc.context()
    text = to_plain(views.discovery_view(result, res[1], ctx, {}))
    assert "Sources checked at block" in text and "complete" not in text.lower()
    assert "Missing a pool" in text or "please add it" in text
    # owner is discovered as a delegator position of its own pool
    res = await svc.run_discovery(UID, addr_bytes(OWNER1))
    result = res[0]
    assert result.found.get(P1) == "active"
    wr = result.wallet
    assert wr is not None and wr.positions[P1].is_owner
    # pending-only position of W1 in P2 became effective at epoch 101
    wallet_links = select(m.wallet_pool_link.c.pool_id, m.wallet_pool_link.c.source).where(
        m.wallet_pool_link.c.address == addr_bytes(W1),
    )
    async with svc.engine.connect() as conn:
        worker_links = {(pool, source) for pool, source in await conn.execute(wallet_links)
                        if source.startswith("worker:")}
    res = await svc.run_discovery(UID, addr_bytes(W1))
    assert res[0].found == {P1: "active", P2: "active", P3: "withdrawal_only"}
    assert P3 in res[0].sources["s3"].pools and P3 not in res[0].sources["s5"].pools  # legacy-only: probe misses it
    text = to_plain(views.discovery_view(res[0], res[1], ctx, {}))
    assert "Legacy request 0: 4 PROS, unlock epoch 101 — claimable" in text
    assert "legacy requests must be claimed before new V5 withdrawals" in text
    async with svc.engine.connect() as conn:
        links = set((await conn.execute(wallet_links)).tuples())
    assert any(source == "bot:s5" for _, source in links)
    assert worker_links and worker_links == {(pool, source) for pool, source in links if source.startswith("worker:")}
    await svc.delete_user(UID)
    async with svc.engine.connect() as conn:
        assert (await conn.execute(select(m.tg_user).where(m.tg_user.c.user_id == UID))).first() is None
        assert (await conn.execute(select(m.discovery_run).where(m.discovery_run.c.address == addr_bytes(W2)))).first() is None
    await svc.engine.dispose()


async def test_gate_closed_views_are_labelled(db_url: str) -> None:
    chain, w = await indexed(db_url)
    async with w.engine.begin() as conn:
        await conn.execute(update(m.gate_state).values(is_open=False, reason="contract upgraded, verification pending",
                                                       upgrade_block=5000))
    await w.engine.dispose()
    svc = bot_service(db_url, chain)
    ctx = await svc.context()
    text = to_plain(views.validator_view(await svc.validator_snapshot(P1), 1, ctx))
    assert "contract upgraded, verification pending" in text
    res = await svc.run_discovery(UID, addr_bytes(W1))
    assert isinstance(res, Unavailable) and res.kind == "gate_closed"
    await svc.engine.dispose()


def test_static_texts() -> None:
    assert "/stop" in START_TEXT and "not node uptime" in HELP_TEXT
