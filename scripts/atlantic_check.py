"""Read-only checks for a tracked wallet on an isolated Atlantic bot deployment."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

from eth_utils import is_hex_address, to_checksum_address
from pydantic import ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection

from pharos_chain.factory import build_reader
from pharos_chain.reader import ChainReader
from pharos_chain.results import Ok
from pharos_chain.state import effective_stake, pending_not_effective
from pharos_common.settings import Settings
from pharos_store import models as m
from pharos_store.db import make_engine

ATLANTIC_CHAIN_ID = 688689
STAKING_PROXY = "0x4100000000000000000000000000000000000000"


def hex_bytes(value: str, length: int) -> bytes:
    if not value.startswith("0x") or len(value) != 2 + length * 2:
        raise ValueError(f"expected a 0x-prefixed {length}-byte hexadecimal value")
    try:
        decoded = bytes.fromhex(value[2:])
    except ValueError:
        raise ValueError(f"expected a 0x-prefixed {length}-byte hexadecimal value") from None
    if len(decoded) != length:
        raise ValueError(f"expected a 0x-prefixed {length}-byte hexadecimal value")
    return decoded


def check_pages(rows: list[dict[str, Any]], base_key: str) -> bool:
    if not rows:
        return False
    expected = rows[0]["payload"].get("pages", 1)
    if type(expected) is not int or expected < 1:
        return False
    keys = {base_key, *(f"{base_key}:p{n}" for n in range(2, expected + 1))}
    return (
        len(rows) == expected
        and {row["dedup_key"] for row in rows} == keys
        and all(row["payload"].get("pages", 1) == expected and row["status"] == "sent"
                and row["sent_at"] is not None and row["telegram_message_id"] is not None for row in rows)
    )


async def change_delivered(conn: AsyncConnection, user_id: int, change_id: int) -> bool:
    outbox = (await conn.execute(select(m.notification_outbox).where(
        m.notification_outbox.c.user_id == user_id,
        m.notification_outbox.c.alert_type != "delayed_changes",
        m.notification_outbox.c.payload["change_ids"].contains([change_id]),
    ))).mappings().all()
    for row in outbox:
        base = row["dedup_key"].split(":p", 1)[0]
        pages = [dict(page) for page in outbox
                 if page["dedup_key"] == base or page["dedup_key"].startswith(base + ":p")]
        if check_pages(pages, base):
            return True
    return False


async def inspect(
    conn: AsyncConnection, reader: ChainReader, user_id: int, wallet: bytes, pool: bytes,
    *, first_epoch: int | None = None, heartbeat_max_age_s: int = 180,
    tx_hash: bytes | None = None, after_change_id: int | None = None, claimable: bool = False,
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []

    def record(name: str, passed: bool, detail: str) -> None:
        checks.append({"check": name, "passed": passed, "detail": detail})

    chain_id = await reader.chain_id()
    chain_ok = isinstance(chain_id, Ok) and chain_id.value == ATLANTIC_CHAIN_ID
    record("atlantic_chain", chain_ok, "chain ID 688689" if chain_ok else "wrong or unavailable chain ID")
    if not chain_ok:
        return checks

    gate = (await conn.execute(select(m.gate_state))).mappings().one_or_none()
    approved = None
    if gate:
        approved = (await conn.execute(select(m.contract_implementation.c.gate_status).where(
            m.contract_implementation.c.address == gate["implementation"]
        ))).scalar_one_or_none()
    gate_ok = bool(gate and gate["is_open"] and not gate["halted"] and approved == "approved")
    record("upgrade_gate", gate_ok, "open and approved" if gate_ok else "closed, halted, or not approved")
    if not gate_ok:
        return checks
    implementation = to_checksum_address(gate["implementation"])
    pinned = await reader.pinned_block()
    if not isinstance(pinned, Ok):
        record("chain_read", False, "cannot obtain a pinned block")
        return checks
    current = await reader.read_many([], pinned.value.number, implementation)
    impl_ok = (
        current.block == pinned.value.number and not current.impl_changed
        and current.implementation == implementation
    )
    record("implementation", impl_ok, "database gate matches chain" if impl_ok else "chain implementation unavailable or changed")
    if not impl_ok:
        return checks

    for component in ("worker", "bot"):
        heartbeat = (await conn.execute(select(m.component_heartbeat).where(
            m.component_heartbeat.c.component == component
        ))).mappings().one_or_none()
        cutoff = datetime.now(UTC) - timedelta(seconds=heartbeat_max_age_s)
        healthy = bool(
            heartbeat and heartbeat["beat_at"] >= cutoff and heartbeat["last_success"] is not None
            and heartbeat["last_success"] >= cutoff
            and (heartbeat["last_error_at"] is None or heartbeat["last_error_at"] <= heartbeat["last_success"])
        )
        record(f"{component}_heartbeat", healthy,
               "recent success" if healthy else f"missing, failed, or no success in {heartbeat_max_age_s} seconds")
    cursor_time = (await conn.execute(select(m.sync_cursor.c.block_timestamp).where(
        m.sync_cursor.c.name == "logs"
    ))).scalar_one_or_none()
    caught_up = cursor_time is not None and cursor_time >= datetime.now(UTC) - timedelta(minutes=10)
    record("indexing_lag", caught_up, "at most 10 minutes" if caught_up else "missing cursor or over 10 minutes")
    user = (await conn.execute(select(m.tg_user.c.blocked_at).where(
        m.tg_user.c.user_id == user_id
    ))).one_or_none()
    watch = (await conn.execute(select(m.watch_wallet.c.created_at).where(
        m.watch_wallet.c.user_id == user_id, m.watch_wallet.c.address == wallet
    ))).first()
    record("wallet_watch", user is not None and user[0] is None and watch is not None,
           "user is not marked blocked and tracks wallet" if user is not None and user[0] is None and watch is not None
           else "user missing, blocked, or wallet not tracked")
    subs = (await conn.execute(select(m.alert_subscription).where(
        m.alert_subscription.c.user_id == user_id,
    ))).mappings().all()
    position = next((s for s in subs if s["scope_type"] == "wallet" and s["scope_id"] == wallet
                     and s["alert_type"] == "position_change"), None)
    digest = next((s for s in subs if s["scope_type"] == "user" and s["alert_type"] == "epoch_close"), None)
    record("position_alert", bool(position and position["enabled"]),
           "enabled" if position and position["enabled"] else "not enabled or not configured")
    record("epoch_digest", bool(digest and digest["enabled"]),
           "enabled" if digest and digest["enabled"] else "not enabled or not configured")
    latest_change = (await conn.execute(select(func.coalesce(func.max(m.state_change.c.id), 0)))).scalar_one()
    record("change_marker", True, f"latest state_change ID: {latest_change}")

    snapshot = (await conn.execute(select(m.position_snapshot).where(
        m.position_snapshot.c.address == wallet, m.position_snapshot.c.pool_id == pool,
    ))).mappings().one_or_none()
    if snapshot is None:
        record("position_snapshot", False, "no worker snapshot for wallet and pool; add the pool and wait for reconciliation")
    else:
        block = snapshot["as_of_block"]
        batch = await reader.read_many([
            reader.call("getDelegator", pool, to_checksum_address(wallet)),
            reader.call("getPendingStakeInfo", pool, to_checksum_address(wallet)),
        ], block, implementation)
        if batch.block != block or batch.impl_changed or batch.implementation != implementation:
            record("position_snapshot", False, "exact-block read unavailable or implementation changed")
        else:
            delegator, pending = batch.results
            effective = effective_stake(delegator, pending)
            immature = pending_not_effective(pending)
            available = all(isinstance(value, Ok) for value in (delegator, pending, effective, immature))
            matches = (
                available and snapshot["stake"] == delegator.value.stake
                and snapshot["effective_stake"] == effective.value and snapshot["pending_amount"] == immature.value
                and snapshot["as_of_time"] >= datetime.now(UTC) - timedelta(minutes=10)
            )
            record("position_snapshot", bool(matches),
                   f"stake, effective and pending match contract at block {block}" if matches
                   else f"stale, unavailable, or differs from contract at block {block}")

    if tx_hash is not None and after_change_id is not None:
        events = (await conn.execute(select(m.chain_event).where(
            m.chain_event.c.tx_hash == tx_hash, m.chain_event.c.address == wallet, m.chain_event.c.pool_id == pool,
            m.chain_event.c.event_name.in_(("StakeDelegated", "WithdrawalQueuedV5")),
        ).order_by(m.chain_event.c.log_index))).mappings().all()
        record("transaction_event", bool(events),
               "matching staking event indexed" if events else "matching delegation or withdrawal event not indexed")
        if events:
            event = events[-1]
            kinds = ("withdrawal_new",) if event["event_name"] == "WithdrawalQueuedV5" else (
                "effective_stake", "pending_amount",
            )
            changes = (await conn.execute(select(m.state_change).where(
                m.state_change.c.id > after_change_id,
                m.state_change.c.scope_id == f"{wallet.hex()}:{pool.hex()}",
                m.state_change.c.scope == ("withdrawal" if event["event_name"] == "WithdrawalQueuedV5" else "position"),
                m.state_change.c.kind.in_(kinds),
                m.state_change.c.to_block >= event["block_number"],
            ))).mappings().all()
            sent = False
            for change in changes:
                if event["event_name"] == "WithdrawalQueuedV5":
                    value = (change["new_value"] or {}).get("v")
                    if (not isinstance(value, dict) or "request_id" not in value or "requestId" not in event["args"]
                            or str(value["request_id"]) != str(event["args"]["requestId"])):
                        continue
                sent = await change_delivered(conn, user_id, change["id"])
                if sent:
                    break
            record("transaction_alert", sent,
                   "later matching change has sent pages; verify the message manually" if sent
                   else "no later matching change with all alert pages sent")
            if claimable:
                request_id = event["args"].get("requestId") if event["event_name"] == "WithdrawalQueuedV5" else None
                request = None
                delivered = False
                if isinstance(request_id, str) and request_id.isascii() and request_id.isdecimal():
                    request = (await conn.execute(select(m.withdrawal_request).where(
                        m.withdrawal_request.c.address == wallet, m.withdrawal_request.c.pool_id == pool,
                        m.withdrawal_request.c.kind == "v5", m.withdrawal_request.c.request_id == int(request_id),
                        m.withdrawal_request.c.status == "active",
                    ))).mappings().one_or_none()
                    claim_changes = (await conn.execute(select(m.state_change).where(
                        m.state_change.c.id > after_change_id,
                        m.state_change.c.scope == "withdrawal",
                        m.state_change.c.scope_id == f"{wallet.hex()}:{pool.hex()}",
                        m.state_change.c.kind == "withdrawal_claimable",
                    ))).mappings().all()
                    for change in claim_changes:
                        value = (change["new_value"] or {}).get("v")
                        if (isinstance(value, dict) and "request_id" in value
                                and str(value["request_id"]) == request_id
                                and await change_delivered(conn, user_id, change["id"])):
                            delivered = True
                            break
                record("withdrawal_claimable", bool(request and request["claimable"] is True and delivered),
                       "request is claimable and alert pages sent" if request and request["claimable"] is True and delivered
                       else "request is not yet claimable or its alert is not sent")

    if first_epoch is not None:
        for epoch in range(first_epoch, first_epoch + 6):
            entry = (await conn.execute(select(m.epoch).where(m.epoch.c.epoch_number == epoch))).mappings().one_or_none()
            status = (await conn.execute(select(m.epoch_digest.c.status).where(
                m.epoch_digest.c.epoch_number == epoch
            ))).scalar_one_or_none()
            base = f"ec:{user_id}:{epoch}"
            outbox = (await conn.execute(select(m.notification_outbox).where(
                m.notification_outbox.c.user_id == user_id,
                (m.notification_outbox.c.dedup_key == base)
                | m.notification_outbox.c.dedup_key.startswith(base + ":p", autoescape=True),
            ))).mappings().all()
            baseline = (await conn.execute(select(m.baseline.c.block_number))).scalar_one_or_none()
            passed = bool(entry and entry["source"] == "event" and entry["boundary_block"] is not None
                          and baseline is not None and entry["boundary_block"] > baseline
                          and watch is not None and entry["boundary_timestamp"] is not None
                          and watch[0] <= entry["boundary_timestamp"] and watch[0] <= entry["recorded_at"]
                          and status == "emitted" and check_pages([dict(row) for row in outbox], base)
                          and all(row["payload"].get("boundary_block") == entry["boundary_block"]
                                  and row["payload"].get("epoch") == epoch for row in outbox))
            record(f"epoch_{epoch}", passed, "all digest pages accepted by Telegram" if passed
                   else "boundary, digest, or sent pages missing")
    return checks


async def run(args: argparse.Namespace) -> int:
    try:
        wallet = hex_bytes(args.wallet, 20)
        pool = hex_bytes(args.pool, 32)
        if not is_hex_address(args.wallet) or not any(wallet) or not any(pool):
            raise ValueError("wallet and pool must be nonzero")
        if args.user_id <= 0 or args.user_id >= 2**63:
            raise ValueError("user ID must be a positive signed 64-bit integer")
        if args.first_epoch is not None and (args.first_epoch < 0 or args.first_epoch > 2**63 - 6):
            raise ValueError("first epoch must fit six consecutive signed 64-bit epoch numbers")
        if (args.tx_hash is None) != (args.after_change_id is None):
            raise ValueError("--tx-hash and --after-change-id must be supplied together")
        if args.claimable and args.tx_hash is None:
            raise ValueError("--claimable requires --tx-hash and --after-change-id")
        tx_hash = hex_bytes(args.tx_hash, 32) if args.tx_hash is not None else None
        if args.after_change_id is not None and not 0 <= args.after_change_id < 2**63:
            raise ValueError("change marker must be a nonnegative signed 64-bit integer")
        settings = Settings(_env_file=None)  # type: ignore[call-arg]
        if settings.chain_id != ATLANTIC_CHAIN_ID or settings.staking_proxy != STAKING_PROXY:
            raise ValueError("application settings must specify Atlantic chain ID and staking proxy")
    except ValidationError:
        print("Invalid application configuration; check the Atlantic environment without sharing credentials.",
              file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"Invalid arguments or configuration: {exc}", file=sys.stderr)
        return 2
    reader = build_reader(settings, "worker")
    engine = make_engine(settings.database_url.get_secret_value())
    try:
        async with engine.connect() as conn:
            async with conn.begin():
                await conn.execute(text("SET TRANSACTION READ ONLY"))
                checks = await inspect(conn, reader, args.user_id, wallet, pool, first_epoch=args.first_epoch,
                                       heartbeat_max_age_s=settings.heartbeat_max_age_s, tx_hash=tx_hash,
                                       after_change_id=args.after_change_id, claimable=args.claimable)
    except SQLAlchemyError:
        print("Database check failed; check connectivity and permissions without sharing credentials.", file=sys.stderr)
        return 2
    finally:
        await reader.rpc.aclose()
        await engine.dispose()
    print(json.dumps({"checks": checks, "telegram_visual_check": "manual"}, indent=2))
    return 0 if all(check["passed"] for check in checks) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--wallet", required=True, help="public wallet address")
    parser.add_argument("--pool", required=True, help="32-byte pool ID")
    parser.add_argument("--user-id", required=True, type=int, help="numeric Telegram user ID")
    parser.add_argument("--first-epoch", type=int, help="first of six consecutive post-setup epochs to check")
    parser.add_argument("--tx-hash", help="delegation or withdrawal transaction hash to check")
    parser.add_argument("--after-change-id", type=int, help="change marker captured before the transaction")
    parser.add_argument("--claimable", action="store_true", help="also check the withdrawal's claimability and alert")
    raise SystemExit(asyncio.run(run(parser.parse_args())))


if __name__ == "__main__":
    main()
