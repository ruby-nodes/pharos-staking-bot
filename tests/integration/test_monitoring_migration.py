from __future__ import annotations

import asyncio

import pytest
from alembic import command
from sqlalchemy import select

from pharos_store import models as m
from pharos_store import repo
from pharos_store.db import alembic_config, make_engine, upgrade_head
from pharos_store.rows import ts

pytestmark = pytest.mark.integration


async def test_m1_history_does_not_send_alerts_on_upgrade(db_url: str) -> None:
    await asyncio.to_thread(command.downgrade, alembic_config(db_url), "0001")
    engine = make_engine(db_url)
    try:
        async with engine.begin() as conn:
            await repo.upsert_epoch(conn, 100, 25, ts(1_790_000_025), 10, [], "event")
            await conn.execute(m.state_change.insert().values(
                change_key="historical", scope="global", scope_id="chain", kind="paused",
                old_value=False, new_value=True, from_block=24, to_block=25,
            ))
        await asyncio.to_thread(upgrade_head, db_url)
        async with engine.connect() as conn:
            assert (await conn.execute(select(m.state_change.c.evaluated))).scalar_one() is True
            digest = (await conn.execute(select(m.epoch_digest))).mappings().one()
            assert (digest["epoch_number"], digest["boundary_block"], digest["status"]) == (100, 25, "skipped")
            assert (await conn.execute(select(m.notification_outbox))).first() is None
    finally:
        await engine.dispose()
