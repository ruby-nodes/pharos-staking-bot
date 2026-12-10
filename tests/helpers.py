"""Helpers shared by integration tests."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from fakechain import MANIFEST, MULTICALL3, PROXY, FakeChain
from pharos_chain.reader import ChainReader
from pharos_chain.rpc import CircuitBreaker, RpcClient
from pharos_common.settings import Settings
from pharos_store import models as m

VOLATILE = {"updated_at", "created_at", "recorded_at", "inserted_at", "ran_at", "beat_at", "approved_at", "decided_at",
            "decision_id", "id", "ref"}


async def no_sleep(_: float) -> None:
    return None


def make_settings(db_url: str, **over: Any) -> Settings:
    base: dict[str, Any] = dict(
        database_url=db_url,
        rpc_urls="http://fake-rpc",
        approved_implementations="0xcFc9B0DCdEdABf2CEfE34d49661C93ae18041e7A",
        confirmation_lag_blocks=5,
        poll_interval_s=0.01,
        reconcile_pools_s=10**9,
        reconcile_positions_s=10**9,
        lookback_max_windows=5,
        rpc_max_retries=2,
        breaker_failure_threshold=1000,
        # Fake chain block times are months old; tests of decision 4 set their own age limit.
        max_alert_age_s=10**9,
    )
    base.update(over)
    return Settings(_env_file=None, **base)  # type: ignore[call-arg]


def make_reader(chain: FakeChain, settings: Settings, max_retries: int | None = None) -> ChainReader:
    rpc = RpcClient(
        "http://fake-rpc",
        rate_per_s=10_000,
        max_concurrency=4,
        max_retries=settings.rpc_max_retries if max_retries is None else max_retries,
        breaker=CircuitBreaker(settings.breaker_failure_threshold, settings.breaker_reset_s),
        transport=chain.transport(),
        sleep=no_sleep,
    )
    return ChainReader(rpc, MANIFEST, staking_proxy=PROXY, multicall3=MULTICALL3,
                       max_calls=settings.multicall_max_calls, lag=settings.confirmation_lag_blocks)


async def dump_chain_state(engine: AsyncEngine) -> dict[str, list[tuple]]:
    out: dict[str, list[tuple]] = {}
    async with engine.connect() as conn:
        for table in m.CHAIN_TABLES:
            cols = [c for c in table.columns if c.name not in VOLATILE]
            rows = (await conn.execute(select(*cols))).all()
            out[table.name] = sorted((tuple(repr(v) for v in r) for r in rows))
    return out


async def run_until_idle(worker: Any, max_ticks: int = 50) -> list[str]:
    labels = []
    for _ in range(max_ticks):
        label = await worker.tick()
        labels.append(label)
        if label != "ok":
            break
        async with worker.engine.connect() as conn:
            cur = (await conn.execute(text("SELECT last_block FROM sync_cursor WHERE name='logs'"))).scalar()
        pinned = min(worker.state.head, worker.state.finalized) - worker.reader.lag
        if cur == pinned:
            break
    return labels
