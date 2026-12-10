from __future__ import annotations

import asyncio

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import inspect, insert, select

from pharos_store import models as m
from pharos_store import repo
from pharos_store.db import alembic_config, make_engine, upgrade_head

pytestmark = pytest.mark.integration
IMPL = bytes.fromhex("ab" * 20)


async def test_0003_upgrades_downgrades_and_matches_models(db_url: str) -> None:
    engine = make_engine(db_url)
    try:
        async with engine.connect() as conn:
            diff = await conn.run_sync(lambda c: compare_metadata(MigrationContext.configure(c), m.metadata))
        assert diff == []

        async with engine.begin() as conn:
            await repo.upsert_impl(conn, IMPL, "x", "structurally_ok", first_seen_block=10)
            await repo.record_impl_decision(conn, IMPL, "rejected", "h")
            decision, = await repo.unapplied_decisions(conn)
            await repo.apply_impl_decision(conn, decision, "x")
            await conn.execute(insert(m.state_change).values(
                change_key="k", scope="global", scope_id="chain", kind="paused", to_block=1))
        await asyncio.to_thread(command.downgrade, alembic_config(db_url), "0002")
        async with engine.connect() as conn:
            tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
            impl_cols = await conn.run_sync(lambda c: {col["name"] for col in inspect(c).get_columns("contract_implementation")})
            change_cols = await conn.run_sync(lambda c: {col["name"] for col in inspect(c).get_columns("state_change")})
        assert "implementation_decision" not in tables
        assert not {"decision", "decided_by", "decided_at", "decision_id"} & impl_cols
        assert "block_time" not in change_cols

        await asyncio.to_thread(upgrade_head, db_url)
        async with engine.connect() as conn:
            row = await repo.get_impl(conn, IMPL)
            assert row["gate_status"] == "rejected" and row["decision"] is None
            assert (await conn.execute(select(m.state_change.c.block_time))).scalar_one() is None
            diff = await conn.run_sync(lambda c: compare_metadata(MigrationContext.configure(c), m.metadata))
        assert diff == []
    finally:
        await engine.dispose()
