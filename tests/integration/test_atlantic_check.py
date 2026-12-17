from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, select, update

from helpers import make_reader, make_settings, run_until_idle
from pharos_store import models as m, repo
from pharos_store.db import make_engine
from pharos_store.rows import addr_bytes
from pharos_worker.worker import Worker
from scenario import P1, W1, scenario
from scripts.atlantic_check import check_pages, hex_bytes, inspect

pytestmark = pytest.mark.integration
UID = 777


@pytest.fixture
async def deployment(db_url):
    chain = scenario(base_ts=int(datetime.now(UTC).timestamp()) - 3000)
    chain.chain_id = 688689
    settings = make_settings(db_url, chain_id=688689)
    engine = make_engine(db_url)
    reader = make_reader(chain, settings)
    worker = Worker(engine, reader, settings)
    await worker.gate.startup()
    async with engine.begin() as conn:
        await conn.execute(insert(m.tg_user).values(user_id=UID))
        await conn.execute(insert(m.watch_wallet).values(user_id=UID, address=addr_bytes(W1)))
        await conn.execute(insert(m.wallet_pool_manual).values(user_id=UID, address=addr_bytes(W1), pool_id=P1))
        await conn.execute(insert(m.alert_subscription), [
            dict(user_id=UID, scope_type="wallet", scope_id=addr_bytes(W1), alert_type="position_change", enabled=True),
            dict(user_id=UID, scope_type="user", scope_id=b"", alert_type="epoch_close", enabled=True),
        ])
    await run_until_idle(worker)
    async with engine.begin() as conn:
        cursor = await repo.get_cursor(conn)
        await repo.mark_dirty(conn, "wallet", [addr_bytes(W1)], cursor["last_block"])
    await worker.tick()
    await worker.heartbeat("ok")
    async with engine.begin() as conn:
        await repo.heartbeat(conn, "bot", True)
    try:
        yield engine, reader, chain
    finally:
        await reader.rpc.aclose()
        await engine.dispose()


def results(rows):
    return {row["check"]: row["passed"] for row in rows}


async def test_real_state_check_and_unavailable_are_distinct(deployment):
    engine, reader, chain = deployment
    async with engine.connect() as conn:
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1))
        assert report and all(report.values()), report
        chain.faults.revert_keys.add("getDelegator")
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1))
        assert not report["position_snapshot"]
        chain.faults.revert_keys.clear()
        chain.chain_id = 1672
        report = await inspect(conn, reader, UID, addr_bytes(W1), P1)
        assert results(report) == {"atlantic_chain": False}


async def test_stale_snapshot_and_failed_heartbeat_do_not_pass(deployment):
    engine, reader, _ = deployment
    async with engine.begin() as conn:
        await conn.execute(update(m.position_snapshot).where(
            m.position_snapshot.c.address == addr_bytes(W1), m.position_snapshot.c.pool_id == P1,
        ).values(as_of_time=datetime.now(UTC) - timedelta(minutes=11)))
        await conn.execute(update(m.component_heartbeat).where(
            m.component_heartbeat.c.component == "bot"
        ).values(last_error_at=datetime.now(UTC) + timedelta(seconds=1)))
    async with engine.connect() as conn:
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1))
        assert not report["position_snapshot"] and not report["bot_heartbeat"]


async def test_six_epoch_check_rejects_missing_or_unsent_pages(deployment):
    engine, reader, _ = deployment
    async with engine.begin() as conn:
        for epoch in range(101, 107):
            block = 3000 + epoch
            await conn.execute(insert(m.epoch).values(
                epoch_number=epoch, boundary_block=block, boundary_timestamp=datetime.now(UTC), source="event",
            ))
            await conn.execute(insert(m.epoch_digest).values(
                epoch_number=epoch, boundary_block=block, status="emitted", recipients=1,
            ))
            await conn.execute(insert(m.notification_outbox).values(
                user_id=UID, dedup_key=f"ec:{UID}:{epoch}", alert_type="epoch_close",
                payload={"epoch": epoch, "boundary_block": block}, rendered_html="digest", plain_text="digest",
                status="retry" if epoch == 106 else "sent", sent_at=datetime.now(UTC), telegram_message_id=epoch,
            ))
    async with engine.connect() as conn:
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1, first_epoch=101))
        assert not report["epoch_106"] and all(report[f"epoch_{i}"] for i in range(101, 106))
    async with engine.begin() as conn:
        await conn.execute(update(m.notification_outbox).where(
            m.notification_outbox.c.dedup_key == f"ec:{UID}:106"
        ).values(status="sent"))
    async with engine.connect() as conn:
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1, first_epoch=101))
        assert all(report[f"epoch_{i}"] for i in range(101, 107))


async def test_transaction_check_requires_matching_sent_user_alert(deployment):
    engine, reader, chain = deployment
    tx_hash = b"\x44" * 32
    async with engine.begin() as conn:
        marker = (await conn.execute(select(m.state_change.c.id).order_by(m.state_change.c.id.desc()).limit(1))).scalar()
        marker = marker or 0
        await conn.execute(insert(m.chain_event).values(
            block_number=3000, log_index=0, tx_hash=tx_hash, tx_index=0, block_hash=b"\x22" * 32,
            event_name="StakeDelegated", pool_id=P1, address=addr_bytes(W1), args={}, raw_topics=[],
            raw_data=b"", implementation=addr_bytes(chain.impl_at(3000)),
        ))
        change_id = (await conn.execute(insert(m.state_change).values(
            change_key="test-delegation", scope="position", scope_id=f"{addr_bytes(W1).hex()}:{P1.hex()}",
            kind="effective_stake", to_block=3000, old_value={"v": "0"}, new_value={"v": "1"},
        ).returning(m.state_change.c.id))).scalar_one()
        await conn.execute(insert(m.notification_outbox).values(
            user_id=UID, dedup_key=f"sd:{UID}:{change_id}", alert_type="position_change",
            payload={"change_ids": [change_id]}, rendered_html="change", plain_text="change",
            status="retry",
        ))
    async with engine.connect() as conn:
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1, tx_hash=tx_hash, after_change_id=marker))
        assert report["transaction_event"] and not report["transaction_alert"]
    async with engine.begin() as conn:
        await conn.execute(update(m.notification_outbox).where(
            m.notification_outbox.c.dedup_key == f"sd:{UID}:{change_id}"
        ).values(status="sent", sent_at=datetime.now(UTC), telegram_message_id=123))
    async with engine.connect() as conn:
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1, tx_hash=tx_hash, after_change_id=marker))
        assert report["transaction_event"] and report["transaction_alert"]
        report = results(await inspect(conn, reader, UID + 1, addr_bytes(W1), P1, tx_hash=tx_hash,
                                       after_change_id=marker))
        assert not report["transaction_alert"]
    async with engine.begin() as conn:
        await conn.execute(update(m.chain_event).where(m.chain_event.c.tx_hash == tx_hash).values(
            event_name="WithdrawalQueuedV5", args={"requestId": "0"},
        ))
        await conn.execute(update(m.state_change).where(m.state_change.c.id == change_id).values(
            scope="withdrawal", kind="withdrawal_new", new_value={"v": {"request_id": "1"}},
        ))
    async with engine.connect() as conn:
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1, tx_hash=tx_hash, after_change_id=marker))
        assert not report["transaction_alert"]
    async with engine.begin() as conn:
        await conn.execute(update(m.state_change).where(m.state_change.c.id == change_id).values(
            new_value={"v": {"request_id": "0"}},
        ))
    async with engine.connect() as conn:
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1, tx_hash=tx_hash, after_change_id=marker))
        assert report["transaction_alert"]
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1, tx_hash=tx_hash,
                                       after_change_id=marker, claimable=True))
        assert not report["withdrawal_claimable"]
    async with engine.begin() as conn:
        await conn.execute(insert(m.withdrawal_request).values(
            kind="v5", pool_id=P1, address=addr_bytes(W1), request_id=0, status="active",
            first_seen_block=3000, last_seen_block=3001, claimable=True,
        ))
        claim_id = (await conn.execute(insert(m.state_change).values(
            change_key="test-claimable", scope="withdrawal", scope_id=f"{addr_bytes(W1).hex()}:{P1.hex()}",
            kind="withdrawal_claimable", to_block=3001, new_value={"v": {"request_id": "0"}},
        ).returning(m.state_change.c.id))).scalar_one()
        await conn.execute(insert(m.notification_outbox).values(
            user_id=UID, dedup_key=f"sd:{UID}:{claim_id}", alert_type="position_change",
            payload={"change_ids": [claim_id]}, rendered_html="claimable", plain_text="claimable",
            status="sent", sent_at=datetime.now(UTC), telegram_message_id=124,
        ))
    async with engine.connect() as conn:
        report = results(await inspect(conn, reader, UID, addr_bytes(W1), P1, tx_hash=tx_hash,
                                       after_change_id=marker, claimable=True))
        assert report["withdrawal_claimable"]


def test_paginated_delivery_and_hex_validation():
    row = {"payload": {"pages": 2}, "status": "sent", "sent_at": datetime.now(UTC), "telegram_message_id": 1}
    assert check_pages([{**row, "dedup_key": "ec:1:2"}, {**row, "dedup_key": "ec:1:2:p2"}], "ec:1:2")
    assert not check_pages([{**row, "dedup_key": "ec:1:2"}], "ec:1:2")
    with pytest.raises(ValueError):
        hex_bytes("0x" + "12" * 19 + "  ", 20)
