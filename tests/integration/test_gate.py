from __future__ import annotations

import gzip
import json
from pathlib import Path

import pytest
from eth_utils import to_checksum_address
from sqlalchemy import select

from fakechain import NEW_IMPL, OLD_IMPL, FakeChain, FakePool, address, pool_id
from helpers import make_reader, make_settings, run_until_idle
from pharos_store import models as m
from pharos_store.db import make_engine
from pharos_store.rows import addr_bytes
from pharos_worker.worker import Worker
from scenario import scenario

pytestmark = pytest.mark.integration
FIX = Path(__file__).resolve().parents[1] / "fixtures"
UPGRADE_BLOCK = 24_449_559


def upgrade_chain() -> FakeChain:
    fx = json.loads((FIX / "upgrade_window.json").read_text())
    impls = json.loads(gzip.decompress((FIX / "implementations.json.gz").read_bytes()))
    c = FakeChain(head=fx["from_block"] + 30)
    c.impl_schedule = [(0, OLD_IMPL), (UPGRADE_BLOCK, NEW_IMPL)]
    c.code = {to_checksum_address(k): bytes.fromhex(v[2:]) for k, v in impls["code"].items()}
    c.base.pools = {pool_id(1): FakePool(pool_id(1), "Alpha", address(101), total_stake=10, delegators=[address(1)])}
    c.logs = list(fx["logs"])
    return c


async def worker_for(db_url: str, chain: FakeChain, approved: str, **over) -> Worker:  # noqa: ANN001
    s = make_settings(db_url, approved_implementations=approved, **over)
    w = Worker(make_engine(db_url), make_reader(chain, s), s)
    await w.gate.startup()
    return w


async def events(w: Worker) -> list[tuple[int, int, str, bytes]]:
    async with w.engine.connect() as conn:
        rows = (await conn.execute(select(m.chain_event.c.block_number, m.chain_event.c.log_index,
                                          m.chain_event.c.event_name, m.chain_event.c.implementation)
                                   .order_by(m.chain_event.c.block_number, m.chain_event.c.log_index))).all()
    return [tuple(r) for r in rows]


async def test_recorded_upgraded_log_closes_gate_and_config_approval_replays(db_url: str) -> None:
    chain = upgrade_chain()
    w = await worker_for(db_url, chain, OLD_IMPL)
    assert await run_until_idle(w) == ["ok"]
    async with w.engine.connect() as conn:
        base = (await conn.execute(select(m.baseline.c.block_number))).scalar()
    assert base < UPGRADE_BLOCK

    chain.head = 24_450_600
    labels = await run_until_idle(w)
    assert labels[-1] == "gate_closed"
    async with w.engine.connect() as conn:
        cur = (await conn.execute(select(m.sync_cursor.c.last_block))).scalar()
        gate = (await conn.execute(select(m.gate_state))).mappings().one()
        impl = (await conn.execute(select(m.contract_implementation).where(
            m.contract_implementation.c.address == addr_bytes(NEW_IMPL)))).mappings().one()
    assert cur == UPGRADE_BLOCK - 1
    assert gate["is_open"] is False and gate["upgrade_block"] == UPGRADE_BLOCK
    assert gate["implementation"] == addr_bytes(NEW_IMPL)
    assert impl["gate_status"] == "structurally_ok"  # manual policy: not approved automatically
    assert impl["first_seen_block"] == UPGRADE_BLOCK
    assert impl["conformance_report"]["verdict"] == "structurally_ok"
    assert all(b < UPGRADE_BLOCK for b, *_ in await events(w))
    assert await w.tick() == "gate_closed"  # stays closed without approval
    await w.engine.dispose()

    # approval through configuration, then restart: ingestion replays from the upgrade block
    w2 = await worker_for(db_url, chain, f"{OLD_IMPL},{NEW_IMPL}")
    chain.requests.clear()
    labels = await run_until_idle(w2)
    assert labels[-1] == "ok"
    evs = await events(w2)
    upgraded = [e for e in evs if e[2] == "Upgraded"]
    assert upgraded and upgraded[0][0] == UPGRADE_BLOCK
    after = [e for e in evs if e[0] >= UPGRADE_BLOCK]
    assert len(after) == 3 and all(e[3] == addr_bytes(NEW_IMPL) for e in after)
    async with w2.engine.connect() as conn:
        cur = (await conn.execute(select(m.sync_cursor.c.last_block))).scalar()
        gate = (await conn.execute(select(m.gate_state))).mappings().one()
    assert gate["is_open"] is True and cur == 24_450_600 - 5
    await w2.engine.dispose()


async def test_auto_structural_policy_reopens_after_probe(db_url: str) -> None:
    chain = upgrade_chain()
    w = await worker_for(db_url, chain, OLD_IMPL, upgrade_policy="auto_structural")
    await run_until_idle(w)
    chain.head = 24_450_600
    labels = await run_until_idle(w)
    if labels[-1] == "gate_closed":
        labels = await run_until_idle(w)
    assert labels[-1] == "ok"
    async with w.engine.connect() as conn:
        impl = (await conn.execute(select(m.contract_implementation.c.gate_status, m.contract_implementation.c.approved_by)
                                   .where(m.contract_implementation.c.address == addr_bytes(NEW_IMPL)))).one()
    assert tuple(impl) == ("approved", "auto_structural")
    await w.engine.dispose()


async def test_rejected_when_bytecode_lacks_selectors(db_url: str) -> None:
    chain = upgrade_chain()
    chain.code[NEW_IMPL] = b"\x60\x00" * 100
    w = await worker_for(db_url, chain, OLD_IMPL, upgrade_policy="auto_structural")
    await run_until_idle(w)
    chain.head = 24_450_600
    assert (await run_until_idle(w))[-1] == "gate_closed"
    async with w.engine.connect() as conn:
        st = (await conn.execute(select(m.contract_implementation.c.gate_status).where(
            m.contract_implementation.c.address == addr_bytes(NEW_IMPL)))).scalar()
    assert st == "rejected"
    await w.engine.dispose()


async def test_implementation_change_seen_only_in_reads(db_url: str) -> None:
    other = to_checksum_address("0x" + "ab" * 20)
    chain = scenario()
    impls = json.loads(gzip.decompress((FIX / "implementations.json.gz").read_bytes()))
    chain.code = {to_checksum_address(k): bytes.fromhex(v[2:]) for k, v in impls["code"].items()}
    chain.code[other] = chain.code[NEW_IMPL]
    chain.impl_schedule = [(0, NEW_IMPL), (4500, other)]
    w = await worker_for(db_url, chain, NEW_IMPL)
    assert await run_until_idle(w) == ["ok"]
    chain.head = 6000
    labels = await run_until_idle(w)
    assert "gate_closed" in labels or labels[-1] == "ok"
    async with w.engine.connect() as conn:
        cur = (await conn.execute(select(m.sync_cursor.c.last_block))).scalar()
        gate = (await conn.execute(select(m.gate_state))).mappings().one()
    assert gate["is_open"] is False and gate["upgrade_block"] == 4500 and cur == 4499
    assert all(b < 4500 for b, *_ in await events(w))
    await w.engine.dispose()
    w2 = await worker_for(db_url, chain, f"{NEW_IMPL},{other}")
    assert (await run_until_idle(w2))[-1] == "ok"
    async with w2.engine.connect() as conn:
        cur = (await conn.execute(select(m.sync_cursor.c.last_block))).scalar()
    assert cur == 5995
    assert [b for b, *_ in await events(w2) if b >= 4500] == [5200, 5300]
    await w2.engine.dispose()
