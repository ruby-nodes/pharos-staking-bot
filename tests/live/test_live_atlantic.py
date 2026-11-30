"""Opt-in compatibility check against Pharos Atlantic testnet."""

import json

import pytest

from pharos_chain.conformance import probe_implementation
from pharos_chain.factory import build_reader
from pharos_chain.results import Ok
from pharos_common.settings import Settings
from pharos_store import repo
from pharos_store.db import make_engine
from pharos_worker.worker import Worker

pytestmark = pytest.mark.live
APPROVED_ATLANTIC_IMPL = "0xc23417b7De6552e047A55216eC3bBB9Af5430eEE"


def atlantic_settings(db_url: str = "postgresql+asyncpg://unused/unused") -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        database_url=db_url,
        rpc_urls=["https://atlantic.dplabs-internal.com"],
        chain_id=688689,
        approved_implementations=[APPROVED_ATLANTIC_IMPL],
        rpc_rate_per_s=0.75,
        rpc_max_concurrency=1,
    )


async def test_live_atlantic_conformance() -> None:
    settings = atlantic_settings()
    reader = build_reader(settings, "worker")
    try:
        chain_id = await reader.chain_id()
        assert isinstance(chain_id, Ok) and chain_id.value == settings.chain_id, chain_id
        pinned = await reader.pinned_block()
        assert isinstance(pinned, Ok), pinned
        block = pinned.value.number
        implementation = (await reader.read_many([], block)).implementation
        assert implementation is not None, f"Could not read the implementation at block {block}"
        report = await probe_implementation(reader, implementation, block)
        assert report.verdict == "structurally_ok", json.dumps(report.to_json(), indent=2)
        assert implementation == APPROVED_ATLANTIC_IMPL, (
            f"Atlantic implementation changed to {implementation}; review the probe and update the allowlist"
        )
    finally:
        await reader.rpc.aclose()


@pytest.mark.integration
async def test_live_atlantic_worker_bootstrap(db_url: str) -> None:
    settings = atlantic_settings(db_url)
    reader = build_reader(settings, "worker")
    engine = make_engine(db_url)
    try:
        worker = Worker(engine, reader, settings)
        await worker.gate.startup()
        pinned = await reader.pinned_block()
        assert isinstance(pinned, Ok), pinned
        assert await worker.ensure_baseline(pinned.value)
        async with engine.connect() as conn:
            baseline = await repo.get_baseline(conn)
            gate = await repo.get_gate(conn)
            assert baseline is not None and baseline["block_number"] == pinned.value.number
            assert gate is not None and gate["is_open"]
    finally:
        await reader.rpc.aclose()
        await engine.dispose()
