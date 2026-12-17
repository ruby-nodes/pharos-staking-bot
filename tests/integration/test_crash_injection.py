"""Crash injection at every transaction boundary of the worker pipeline and the outbox sender.

Each case runs the same pipeline as a clean run, raises at one boundary (simulating a kill), restarts the
component with fresh in-memory state, finishes the pipeline, and compares the database with the clean run:
identical chain state and the same outbox rows, with no duplicates and none missing.
"""

from __future__ import annotations

import itertools
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from sqlalchemy import func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert

from helpers import VOLATILE, dump_chain_state, make_reader, make_settings, run_until_idle
from pharos_bot.outbox import OutboxSender
from pharos_common.metrics import Metrics
from pharos_store import models as m
from pharos_store import repo
from pharos_store.db import make_engine
from pharos_store.rows import addr_bytes
from pharos_worker.retention import run_retention
from pharos_worker.worker import REJECTED_WATCH_INTERVAL_S, CrashPoint, Worker
from scenario import OTHER_IMPL, P1, P2, THIRD_IMPL, W1, reupgrade_scenario, upgrade_scenario

pytestmark = pytest.mark.integration
ADMIN, WATCHERS = 900, (10, 11)
LATER = datetime.now(UTC) + timedelta(days=40)
# Delivery bookkeeping and wall-clock times differ between runs by design.
EXTRA_VOLATILE = VOLATILE | {"lease_until", "sent_at", "not_before", "telegram_message_id", "attempts"}


def _stable(value: Any, idmap: dict[int, str]) -> Any:
    """Replace state_change IDs (sequence values differ after rolled-back transactions) by change keys."""
    if isinstance(value, dict):
        return {k: ([idmap[i] for i in v] if k == "change_ids" else idmap[v] if k == "change_id" else _stable(v, idmap))
                for k, v in value.items()}
    return value


def _stable_key(key: str, idmap: dict[int, str]) -> str:
    key = _stable_decision(key)
    match = re.fullmatch(r"(sd:\d+:|dl:\d+:c)(\d+)(:p\d+)?", key)
    return f"{match[1]}{idmap[int(match[2])]}{match[3] or ''}" if match else key


def _stable_decision(text: str) -> str:
    """The impl_rejected subject names the decision ID, a sequence value that differs between databases."""
    return re.sub(r"((?:impl_rejected:|'kind': 'impl_rejected', 'subject': ')[0-9a-f]{40}:)\d+", r"\1D", text)


async def dump(engine, idmap: dict[int, str]) -> dict[str, list[tuple]]:  # noqa: ANN001
    out = await dump_chain_state(engine)
    async with engine.connect() as conn:
        for table in (m.epoch_digest, m.discovery_run, m.implementation_decision, m.wallet_pool_link, m.tg_user):
            cols = [c for c in table.columns if c.name not in EXTRA_VOLATILE]
            rows = (await conn.execute(select(*cols))).all()
            out[table.name] = sorted(tuple(repr(v) for v in r) for r in rows)
        q = m.notification_outbox.c
        rows = (await conn.execute(select(q.dedup_key, q.user_id, q.alert_type, q.payload, q.rendered_html,
                                          q.plain_text, q.status))).all()
        out["notification_outbox"] = sorted(
            (_stable_key(r.dedup_key, idmap), r.user_id, r.alert_type, _stable_decision(repr(_stable(r.payload, idmap))),
             re.sub(r"(sd|dl):(\d+):c?\d+", r"\1:\2", r.rendered_html), r.plain_text, r.status) for r in rows
        )
    return out


async def change_ids(engine) -> dict[int, str]:  # noqa: ANN001
    async with engine.connect() as conn:
        return dict((await conn.execute(select(m.state_change.c.id, m.state_change.c.change_key))).tuples().all())


@dataclass
class Crash:
    point: str | None
    nth: int = 1
    hits: dict[str, int] = field(default_factory=dict)
    fired: list[str] = field(default_factory=list)

    def __call__(self, point: str) -> None:
        self.hits[point] = self.hits.get(point, 0) + 1
        if not self.fired and point == self.point and self.hits[point] == self.nth:
            self.fired.append(point)
            raise CrashPoint(point)


async def pipeline(db_url: str, crash: Crash, *, upgraded_log: bool = True, rejected: bool = False) -> dict[str, list[tuple]]:
    """With `rejected`, admins reject OTHER_IMPL; the proxy is then upgraded to THIRD_IMPL, which is approved."""
    chain = reupgrade_scenario() if rejected else upgrade_scenario()
    if not upgraded_log:  # the implementation change is then only visible in reads
        chain.logs = [lg for lg in chain.logs if int(lg["blockNumber"], 16) != 4500]
    settings = make_settings(db_url, admin_user_ids=[ADMIN], eval_interval_s=0.001)
    # The rejected-gate watch runs at most once per interval; this clock makes it due on every tick.
    ticks = itertools.count(step=REJECTED_WATCH_INTERVAL_S)
    clock = {"clock": lambda: float(next(ticks))} if rejected else {}

    async def start() -> Worker:
        w = Worker(make_engine(db_url), make_reader(chain, settings), settings, crash_hook=crash, **clock)
        await w.gate.startup()
        return w

    worker = await start()
    async with worker.engine.begin() as conn:
        await conn.execute(insert(m.tg_user), [{"user_id": u} for u in (ADMIN, *WATCHERS)])
        for u in WATCHERS:
            await conn.execute(insert(m.watch_validator), [{"user_id": u, "pool_id": p} for p in (P1, P2)])
            await conn.execute(insert(m.watch_wallet).values(user_id=u, address=addr_bytes(W1)))

    async def step(fn: Callable[[Worker], Awaitable[Any]]) -> None:
        nonlocal worker
        try:
            await fn(worker)
        except CrashPoint:
            await worker.reader.rpc.aclose()
            await worker.engine.dispose()
            worker = await start()  # restart: no in-memory state survives
            await fn(worker)

    async def until_idle(w: Worker) -> None:
        await run_until_idle(w)

    async def head(w: Worker) -> None:
        chain.head = 6000
        await run_until_idle(w)

    async def approve(w: Worker) -> None:
        async with w.engine.begin() as conn:
            if not (await conn.execute(select(m.implementation_decision))).first():
                await repo.record_impl_decision(conn, addr_bytes(OTHER_IMPL), "approved", "admin-hash")

    def decide(implementation: str, decision: str) -> Callable[[Worker], Awaitable[None]]:
        async def record(w: Worker) -> None:
            d = m.implementation_decision.c
            async with w.engine.begin() as conn:
                if not (await conn.execute(select(d.id).where(d.address == addr_bytes(implementation),
                                                              d.decision == decision))).first():
                    await repo.record_impl_decision(conn, addr_bytes(implementation), decision, "admin-hash")
        return record

    async def reupgrade(w: Worker) -> None:
        chain.head = 7000
        await run_until_idle(w)

    async def stuck_outbox(w: Worker) -> None:
        async with w.engine.begin() as conn:
            await conn.execute(pg_insert(m.notification_outbox).values(
                user_id=WATCHERS[0], dedup_key="stuck", alert_type="epoch_close", payload={}, rendered_html="s",
                plain_text="s", status="retry", created_at=func.now() - timedelta(minutes=11),
            ).on_conflict_do_nothing())
        await w.check_operator()

    async def deliver_some(w: Worker) -> None:
        # Simulate delivery so retention has terminal outbox rows to delete.
        async with w.engine.begin() as conn:
            await conn.execute(update(m.notification_outbox).where(
                m.notification_outbox.c.user_id == WATCHERS[1]).values(status="sent"))

    async def retention(w: Worker) -> None:
        await run_retention(w.engine, settings, now=LATER, crash=w._crash)

    try:
        steps: tuple[Callable[[Worker], Awaitable[Any]], ...] = (
            (until_idle, head, decide(OTHER_IMPL, "rejected"), until_idle, reupgrade, until_idle,
             decide(THIRD_IMPL, "approved"), until_idle, until_idle, stuck_outbox, deliver_some) if rejected else
            (until_idle, head, until_idle, approve, until_idle, until_idle, stuck_outbox, deliver_some))
        for fn in steps:
            await step(fn)
        idmap = await change_ids(worker.engine)  # retention below deletes old state changes
        await step(retention)
        async with worker.engine.connect() as conn:
            gate = await repo.get_gate(conn)
            cur = await repo.get_cursor(conn)
        assert gate["is_open"] and cur["last_block"] == (6995 if rejected else 5995)
        assert gate["implementation"] == addr_bytes(THIRD_IMPL if rejected else OTHER_IMPL)
        return await dump(worker.engine, idmap)
    finally:
        await worker.reader.rpc.aclose()
        await worker.engine.dispose()


async def reset(db_url: str) -> None:
    engine = make_engine(db_url)
    async with engine.begin() as conn:
        for t in reversed(m.metadata.sorted_tables):
            await conn.execute(t.delete())
    await engine.dispose()


def assert_same(got: dict[str, list[tuple]], expected: dict[str, list[tuple]]) -> None:
    for name in expected:
        assert got[name] == expected[name], name
    keys = [row[0] for row in got["notification_outbox"]]  # dedup_key
    assert len(keys) == len(set(keys))


WORKER_POINTS = [
    ("window:after_insert", 1), ("window:after_insert", 3), ("window:before_commit", 1), ("window:before_commit", 2),
    ("window:after_commit", 1), ("window:after_commit", 2), ("window:after_commit", 3),
    ("reconcile:global_before_commit", 1), ("reconcile:pools_before_commit", 1), ("reconcile:pools_before_commit", 3),
    ("reconcile:wallet_before_commit", 1), ("reconcile:wallet_before_commit", 2),
    ("rediscovery:before_commit", 1), ("rediscovery:before_commit", 2), ("alerts:before_commit", 1), ("digest:before_commit", 1),
    ("gate:probe_before_commit", 1), ("gate:decision_before_commit", 1), ("gate:reopen_before_commit", 1),
    ("operator:before_commit", 1), ("retention:before_commit", 1), ("retention:after_batch", 1),
]


@pytest.fixture(scope="module")
def clean_runs() -> dict[bool, dict[str, list[tuple]]]:
    return {}


@pytest.mark.parametrize("point,nth", WORKER_POINTS, ids=[f"{p}#{n}" for p, n in WORKER_POINTS])
async def test_worker_crash_at_transaction_boundary_restarts_to_identical_state(
    db_url: str, clean_runs: dict, point: str, nth: int,
) -> None:
    if True not in clean_runs:
        clean_runs[True] = await pipeline(db_url, Crash(None))
        await reset(db_url)
    crash = Crash(point, nth)
    got = await pipeline(db_url, crash)
    assert crash.fired == [point], f"{point}#{nth} was not reached: {crash.hits}"
    assert_same(got, clean_runs[True])
    assert any(row[0].startswith("op:") for row in got["notification_outbox"])


@pytest.mark.parametrize("point", ["gate:impl_change_before_commit", "gate:probe_before_commit"])
async def test_crash_while_closing_gate_on_implementation_change_seen_in_reads(
    db_url: str, clean_runs: dict, point: str,
) -> None:
    if False not in clean_runs:
        clean_runs[False] = await pipeline(db_url, Crash(None), upgraded_log=False)
        await reset(db_url)
    crash = Crash(point)
    got = await pipeline(db_url, crash, upgraded_log=False)
    assert crash.fired == [point], crash.hits

    def probe_block_free(d: dict[str, list[tuple]]) -> dict[str, list[tuple]]:
        # A probe redone after the restart reads at the then-current pinned block, not the reconcile block.
        rows = [tuple(re.sub(r"'block': \d+", "'block': B", v) for v in r) for r in d["contract_implementation"]]
        return {**d, "contract_implementation": rows}

    assert_same(probe_block_free(got), probe_block_free(clean_runs[False]))


REJECTED_POINTS = [
    ("gate:decision_before_commit", 1), ("gate:rejected_impl_change_before_commit", 1), ("gate:probe_before_commit", 2),
    ("gate:decision_before_commit", 2), ("gate:reopen_before_commit", 1), ("window:after_commit", 3),
]


@pytest.mark.parametrize("point,nth", REJECTED_POINTS, ids=[f"{p}#{n}" for p, n in REJECTED_POINTS])
async def test_crash_while_moving_a_rejected_gate_to_a_later_upgrade(
    db_url: str, clean_runs: dict, point: str, nth: int,
) -> None:
    """Review R2: OTHER_IMPL is rejected, the proxy is upgraded to THIRD_IMPL, and the gate follows it."""
    if "rejected" not in clean_runs:
        clean_runs["rejected"] = await pipeline(db_url, Crash(None), rejected=True)
        await reset(db_url)
    crash = Crash(point, nth)
    got = await pipeline(db_url, crash, rejected=True)
    assert crash.fired == [point], f"{point}#{nth} was not reached: {crash.hits}"
    assert_same(got, clean_runs["rejected"])
    keys = [row[0] for row in got["notification_outbox"]]
    assert f"op:{ADMIN}:gate_closed:{THIRD_IMPL.lower()}:6500" in keys
    assert f"op:{ADMIN}:gate_reopened:{addr_bytes(THIRD_IMPL).hex()}:6500" in keys
    epochs = {int(r[0]) for r in got["epoch"]}
    assert 101 in epochs and 102 not in epochs  # the epoch change at block 5000 was emitted under the rejected impl


# ---------------------------------------------------------------- outbox sender


class FakeBot:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    async def send_message(self, chat_id: int, text: str, *, parse_mode: str | None) -> Any:
        self.calls.append((chat_id, text))
        return SimpleNamespace(message_id=len(self.calls))


async def drain(db_url: str, crash: Crash, metrics: Metrics | None = None) -> tuple[list[tuple], FakeBot]:
    engine = make_engine(db_url)
    settings = make_settings(db_url)
    bot = FakeBot()
    now = [0.0]
    q = m.notification_outbox
    try:
        async with engine.begin() as conn:
            await conn.execute(insert(m.tg_user), [{"user_id": u} for u in (1, 2, 3)])
            await conn.execute(insert(q), [
                {"user_id": 1 + i % 3, "dedup_key": f"k{i}", "alert_type": "epoch_close", "payload": {"i": i},
                 "rendered_html": f"<b>m{i}</b>", "plain_text": f"m{i}"} for i in range(9)
            ])
        sender = OutboxSender(engine, bot, settings, clock=lambda: now[0], crash_hook=crash, metrics=metrics)
        for _ in range(200):
            try:
                now[0] += await sender.dispatch_once()
            except CrashPoint:
                # Restart after the lease expired while the process was down.
                async with engine.begin() as conn:
                    await conn.execute(update(q).where(q.c.status == "sending").values(
                        lease_until=func.now() - timedelta(seconds=1)))
                sender = OutboxSender(engine, bot, settings, clock=lambda: now[0], crash_hook=crash)
                now[0] += 1
            async with engine.connect() as conn:
                if (await conn.execute(select(func.count()).where(q.c.status != "sent"))).scalar_one() == 0:
                    break
        async with engine.connect() as conn:
            rows = (await conn.execute(select(q.c.dedup_key, q.c.user_id, q.c.status, q.c.plain_text)
                                       .order_by(q.c.dedup_key))).all()
        return [tuple(r) for r in rows], bot
    finally:
        await engine.dispose()


@pytest.mark.parametrize("point,nth,duplicate", [
    ("outbox:claimed", 1, False), ("outbox:claimed", 4, False),
    ("outbox:sent", 2, True), ("outbox:finish_before_commit", 3, True),
])
async def test_outbox_sender_crash_redelivers_without_losing_or_duplicating_rows(
    db_url: str, point: str, nth: int, duplicate: bool,
) -> None:
    metrics = Metrics()
    clean, clean_bot = await drain(db_url, Crash(None), metrics)
    assert 'pharos_outbox_delivery_total{result="sent"} 9' in metrics.render()
    await reset(db_url)
    crash = Crash(point, nth)
    got, bot = await drain(db_url, crash)
    assert crash.fired == [point]
    assert got == clean and all(row[2] == "sent" for row in got) and len(got) == 9
    assert sorted(set(bot.calls)) == sorted(clean_bot.calls)
    # Decision 5: a crash after Telegram accepted a message resends it once (at-least-once); otherwise none.
    assert len(bot.calls) - len(clean_bot.calls) == (1 if duplicate else 0)
