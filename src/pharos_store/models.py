from __future__ import annotations

from decimal import Decimal
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    MetaData,
    Numeric,
    PrimaryKeyConstraint,
    SmallInteger,
    Table,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, TIMESTAMP
from sqlalchemy.types import TypeDecorator

metadata = MetaData(
    naming_convention={
        "ix": "ix_%(column_0_label)s",
        "uq": "uq_%(table_name)s_%(column_0_name)s",
        "ck": "ck_%(table_name)s_%(constraint_name)s",
        "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
        "pk": "pk_%(table_name)s",
    }
)


class Wei(TypeDecorator[int]):
    """NUMERIC(78,0) mapped to exact Python ints."""

    impl = Numeric(78, 0, asdecimal=True)
    cache_ok = True

    def process_bind_param(self, value: Any, dialect: Any) -> Decimal | None:
        if value is None:
            return None
        if isinstance(value, bool) or not isinstance(value, int):
            raise TypeError("Wei columns accept int only")
        return Decimal(value)

    def process_result_value(self, value: Any, dialect: Any) -> int | None:
        if value is None:
            return None
        d = Decimal(value)
        if d != d.to_integral_value():
            raise ValueError("non-integral NUMERIC in wei column")
        return int(d)


def TS(**kw: Any) -> Column[Any]:  # noqa: N802
    return Column(TIMESTAMP(timezone=True), **kw)


def wei(name: str, nullable: bool = True) -> Column[Any]:
    return Column(name, Wei(), nullable=nullable)


def nonneg(table: str, *cols: str) -> list[CheckConstraint]:
    return [CheckConstraint(f"{c} >= 0", name=f"{c}_nonneg") for c in cols]


def bytes_len(col: str, n: int) -> CheckConstraint:
    return CheckConstraint(f"octet_length({col}) = {n}", name=f"{col}_len")


def now() -> Any:
    return func.now()


# ---------------------------------------------------------------- chain domain (worker)

baseline = Table(
    "baseline",
    metadata,
    Column("id", SmallInteger, primary_key=True, server_default=text("1")),
    Column("block_number", BigInteger, nullable=False),
    Column("block_hash", LargeBinary, nullable=False),
    TS(name="block_timestamp", nullable=False),
    Column("implementation", LargeBinary, nullable=False),
    Column("abi_sha256", Text, nullable=False),
    Column("lookback_from", BigInteger),
    Column("lookback_to", BigInteger),
    Column("last_epoch_found", BigInteger),
    Column("statement", Text, nullable=False),
    TS(name="created_at", nullable=False, server_default=now()),
    CheckConstraint("id = 1", name="single_row"),
    bytes_len("block_hash", 32),
    bytes_len("implementation", 20),
)

contract_implementation = Table(
    "contract_implementation",
    metadata,
    Column("address", LargeBinary, primary_key=True),
    Column("first_seen_block", BigInteger),
    Column("upgrade_tx", LargeBinary),
    Column("abi_sha256", Text, nullable=False),
    Column("gate_status", Text, nullable=False),
    Column("conformance_report", JSONB),
    Column("approved_by", Text),
    TS(name="approved_at"),
    TS(name="updated_at", nullable=False, server_default=now()),
    # The last admin decision applied by the worker (from implementation_decision). An admin rejection is
    # sticky: later probes and the configuration seed do not override it; only an admin approval does.
    Column("decision", Text),
    Column("decided_by", Text),
    TS(name="decided_at"),
    Column("decision_id", BigInteger),
    CheckConstraint(
        "gate_status IN ('unknown','probing','structurally_ok','approved','rejected')", name="gate_status_valid"
    ),
    CheckConstraint("decision IS NULL OR decision IN ('approved','rejected')", name="decision_valid"),
    bytes_len("address", 20),
)

gate_state = Table(
    "gate_state",
    metadata,
    Column("id", SmallInteger, primary_key=True, server_default=text("1")),
    Column("implementation", LargeBinary, nullable=False),
    Column("is_open", Boolean, nullable=False),
    Column("reason", Text),
    Column("upgrade_block", BigInteger),
    Column("halted", Boolean, nullable=False, server_default=text("false")),
    Column("halt_reason", Text),
    TS(name="updated_at", nullable=False, server_default=now()),
    CheckConstraint("id = 1", name="single_row"),
)

sync_cursor = Table(
    "sync_cursor",
    metadata,
    Column("name", Text, primary_key=True),
    Column("last_block", BigInteger, nullable=False),
    Column("block_hash", LargeBinary, nullable=False),
    TS(name="block_timestamp"),
    TS(name="updated_at", nullable=False, server_default=now()),
    CheckConstraint("last_block >= 0", name="last_block_nonneg"),
)

chain_event = Table(
    "chain_event",
    metadata,
    Column("block_number", BigInteger, nullable=False),
    Column("log_index", Integer, nullable=False),
    Column("tx_hash", LargeBinary, nullable=False),
    Column("tx_index", Integer, nullable=False),
    Column("block_hash", LargeBinary, nullable=False),
    Column("topic0", LargeBinary),
    Column("event_name", Text, nullable=False),
    Column("pool_id", LargeBinary),
    Column("address", LargeBinary),
    Column("epoch", BigInteger),
    Column("args", JSONB, nullable=False),
    Column("raw_topics", ARRAY(LargeBinary), nullable=False),
    Column("raw_data", LargeBinary, nullable=False),
    Column("decode_error", Text),
    Column("implementation", LargeBinary, nullable=False),
    TS(name="inserted_at", nullable=False, server_default=now()),
    PrimaryKeyConstraint("block_number", "log_index"),
    Index("ix_chain_event_pool", "pool_id", "block_number"),
    Index("ix_chain_event_address", "address", "block_number"),
    Index("ix_chain_event_name", "event_name", "block_number"),
)

epoch = Table(
    "epoch",
    metadata,
    Column("epoch_number", BigInteger, primary_key=True),
    Column("boundary_block", BigInteger),
    TS(name="boundary_timestamp"),
    wei("total_stake"),
    Column("active_count", Integer),
    Column("source", Text, nullable=False),
    TS(name="recorded_at", nullable=False, server_default=now()),
    CheckConstraint("source IN ('event','baseline_read')", name="source_valid"),
    *nonneg("epoch", "total_stake"),
)

epoch_active_validator = Table(
    "epoch_active_validator",
    metadata,
    Column("epoch_number", BigInteger, ForeignKey("epoch.epoch_number", ondelete="CASCADE"), nullable=False),
    Column("pool_id", LargeBinary, nullable=False),
    Column("position", Integer, nullable=False),
    PrimaryKeyConstraint("epoch_number", "pool_id"),
)

validator_reward = Table(
    "validator_reward",
    metadata,
    Column("epoch_number", BigInteger, nullable=False),
    Column("pool_id", LargeBinary, nullable=False),
    Column("owner", LargeBinary, nullable=False),
    Column("block_number", BigInteger, nullable=False),
    wei("base_reward", False),
    wei("fee_reward", False),
    wei("total_reward", False),
    PrimaryKeyConstraint("epoch_number", "pool_id"),
    *nonneg("validator_reward", "base_reward", "fee_reward", "total_reward"),
)

pool = Table(
    "pool",
    metadata,
    Column("pool_id", LargeBinary, primary_key=True),
    Column("ref", Integer, Identity(), nullable=False, unique=True),
    Column("sources", ARRAY(Text), nullable=False),
    Column("pool_exists", Boolean),
    Column("first_seen_block", BigInteger),
    TS(name="updated_at", nullable=False, server_default=now()),
    bytes_len("pool_id", 32),
)

SNAPSHOT_COMMON = ("as_of_block", "as_of_time", "availability", "last_known")

pool_snapshot = Table(
    "pool_snapshot",
    metadata,
    Column("pool_id", LargeBinary, ForeignKey("pool.pool_id", ondelete="CASCADE"), primary_key=True),
    Column("as_of_block", BigInteger, nullable=False),
    TS(name="as_of_time", nullable=False),
    Column("availability", JSONB, nullable=False),
    Column("last_known", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("description", Text),
    Column("endpoint", Text),
    Column("owner", LargeBinary),
    Column("raw_status", SmallInteger),
    Column("derived_status", Text),
    wei("total_stake"),
    wei("stake_snapshot"),
    wei("pending_withdraw_stake"),
    Column("pending_withdraw_window", Integer),
    Column("pending_owner", LargeBinary),
    Column("is_pending_update", Boolean),
    wei("commission_rate"),
    wei("pending_commission_rate"),
    Column("pending_commission_epoch", BigInteger),
    Column("delegation_enabled", Boolean),
    wei("delegator_count"),
    Column("listed_delegator_count", Integer),
    wei("owner_reward"),
    TS(name="updated_at", nullable=False, server_default=now()),
    *nonneg("pool_snapshot", "total_stake", "stake_snapshot", "pending_withdraw_stake", "commission_rate",
            "pending_commission_rate", "delegator_count", "owner_reward"),
)

global_snapshot = Table(
    "global_snapshot",
    metadata,
    Column("id", SmallInteger, primary_key=True, server_default=text("1")),
    Column("as_of_block", BigInteger, nullable=False),
    TS(name="as_of_time", nullable=False),
    Column("availability", JSONB, nullable=False),
    Column("last_known", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    Column("current_epoch", BigInteger),
    Column("paused", Boolean),
    wei("total_stake"),
    wei("commission_scale"),
    Column("epoch_duration_ms", BigInteger),
    Column("chain_config", LargeBinary),
    Column("implementation", LargeBinary),
    Column("head_block", BigInteger),
    Column("finalized_block", BigInteger),
    TS(name="updated_at", nullable=False, server_default=now()),
    CheckConstraint("id = 1", name="single_row"),
    *nonneg("global_snapshot", "total_stake", "commission_scale"),
)

pool_participant = Table(
    "pool_participant",
    metadata,
    Column("pool_id", LargeBinary, nullable=False),
    Column("address", LargeBinary, nullable=False),
    Column("source", Text, nullable=False),
    Column("first_seen_block", BigInteger, nullable=False),
    Column("last_seen_block", BigInteger, nullable=False),
    Column("listed", Boolean, nullable=False, server_default=text("false")),
    PrimaryKeyConstraint("pool_id", "address"),
    Index("ix_pool_participant_address", "address"),
)

wallet_pool_link = Table(
    "wallet_pool_link",
    metadata,
    Column("address", LargeBinary, nullable=False),
    Column("pool_id", LargeBinary, nullable=False),
    Column("source", Text, nullable=False),
    Column("as_of_block", BigInteger, nullable=False),
    TS(name="updated_at", nullable=False, server_default=now()),
    PrimaryKeyConstraint("address", "pool_id", "source"),
    CheckConstraint("source ~ '^(bot|worker)[:]s[1-6]$'", name="source_valid"),
)

position_snapshot = Table(
    "position_snapshot",
    metadata,
    Column("address", LargeBinary, nullable=False),
    Column("pool_id", LargeBinary, nullable=False),
    Column("as_of_block", BigInteger, nullable=False),
    TS(name="as_of_time", nullable=False),
    Column("availability", JSONB, nullable=False),
    Column("last_known", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    wei("stake"),
    wei("principal_stake"),
    wei("pending_amount"),
    Column("activation_epoch", BigInteger),
    Column("can_activate_now", Boolean),
    wei("effective_stake"),
    wei("unclaimed_reward"),
    Column("classification", Text),
    TS(name="updated_at", nullable=False, server_default=now()),
    PrimaryKeyConstraint("address", "pool_id"),
    *nonneg("position_snapshot", "stake", "principal_stake", "pending_amount", "effective_stake", "unclaimed_reward"),
)

withdrawal_request = Table(
    "withdrawal_request",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("kind", Text, nullable=False),
    Column("pool_id", LargeBinary, nullable=False),
    Column("address", LargeBinary, nullable=False),
    wei("request_id", False),
    wei("amount"),
    wei("principal_amount"),
    wei("reward_amount"),
    Column("unlock_epoch", BigInteger),
    Column("status", Text, nullable=False),
    Column("queued_block", BigInteger),
    Column("queued_log_index", Integer),
    Column("queued_tx", LargeBinary),
    Column("first_seen_block", BigInteger, nullable=False),
    Column("last_seen_block", BigInteger, nullable=False),
    Column("closed_block", BigInteger),
    Column("claimable", Boolean),
    CheckConstraint("kind IN ('v5','legacy')", name="kind_valid"),
    CheckConstraint("status IN ('active','claimed','disappeared')", name="status_valid"),
    *nonneg("withdrawal_request", "request_id", "amount", "principal_amount", "reward_amount"),
    Index(
        "uq_withdrawal_request_active",
        "pool_id",
        "address",
        "kind",
        "request_id",
        unique=True,
        postgresql_where=text("status = 'active'"),
    ),
)

state_change = Table(
    "state_change",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("change_key", Text, nullable=False, unique=True),
    Column("scope", Text, nullable=False),
    Column("scope_id", Text, nullable=False),
    Column("kind", Text, nullable=False),
    Column("old_value", JSONB),
    Column("new_value", JSONB),
    Column("from_block", BigInteger),
    Column("to_block", BigInteger, nullable=False),
    Column("evaluated", Boolean, nullable=False, server_default=text("false")),
    TS(name="created_at", nullable=False, server_default=now()),
    # Block time of to_block; alerts older than MAX_ALERT_AGE_S are summarised instead of sent (decision 4).
    TS(name="block_time"),
    CheckConstraint("scope IN ('pool','position','global','withdrawal')", name="scope_valid"),
    Index("ix_state_change_unevaluated", "id", postgresql_where=text("NOT evaluated")),
)

dirty_entity = Table(
    "dirty_entity",
    metadata,
    Column("scope", Text, nullable=False),
    Column("entity_id", LargeBinary, nullable=False),
    Column("since_block", BigInteger, nullable=False),
    PrimaryKeyConstraint("scope", "entity_id"),
    CheckConstraint("scope IN ('pool','wallet','position','global','discovery')", name="scope_valid"),
)

component_heartbeat = Table(
    "component_heartbeat",
    metadata,
    Column("component", Text, primary_key=True),
    TS(name="beat_at", nullable=False, server_default=now()),
    TS(name="last_success"),
    TS(name="last_error_at"),
    Column("last_error", Text),
    Column("details", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
)

# ---------------------------------------------------------------- user domain (bot)

tg_user = Table(
    "tg_user",
    metadata,
    Column("user_id", BigInteger, primary_key=True, autoincrement=False),
    TS(name="created_at", nullable=False, server_default=now()),
    TS(name="blocked_at"),
    Column("settings", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
)


def _user_fk() -> Column[Any]:
    return Column("user_id", BigInteger, ForeignKey("tg_user.user_id", ondelete="CASCADE"), nullable=False)


watch_validator = Table(
    "watch_validator",
    metadata,
    _user_fk(),
    Column("pool_id", LargeBinary, nullable=False),
    TS(name="created_at", nullable=False, server_default=now()),
    PrimaryKeyConstraint("user_id", "pool_id"),
    bytes_len("pool_id", 32),
)

watch_wallet = Table(
    "watch_wallet",
    metadata,
    _user_fk(),
    Column("address", LargeBinary, nullable=False),
    Column("label", Text),
    TS(name="created_at", nullable=False, server_default=now()),
    PrimaryKeyConstraint("user_id", "address"),
    bytes_len("address", 20),
    CheckConstraint("label IS NULL OR char_length(label) <= 32", name="label_len"),
)

wallet_pool_manual = Table(
    "wallet_pool_manual",
    metadata,
    _user_fk(),
    Column("address", LargeBinary, nullable=False),
    Column("pool_id", LargeBinary, nullable=False),
    TS(name="created_at", nullable=False, server_default=now()),
    PrimaryKeyConstraint("user_id", "address", "pool_id"),
    bytes_len("address", 20),
    bytes_len("pool_id", 32),
)

discovery_run = Table(
    "discovery_run",
    metadata,
    Column("address", LargeBinary, nullable=False),
    Column("writer", Text, nullable=False),
    Column("as_of_block", BigInteger, nullable=False),
    TS(name="as_of_time", nullable=False),
    Column("sources", JSONB, nullable=False),
    Column("classifications", JSONB, nullable=False),
    TS(name="ran_at", nullable=False, server_default=now()),
    PrimaryKeyConstraint("address", "writer"),
    CheckConstraint("writer IN ('bot','worker')", name="writer_valid"),
)

alert_subscription = Table(
    "alert_subscription",
    metadata,
    _user_fk(),
    Column("scope_type", Text, nullable=False),
    Column("scope_id", LargeBinary, nullable=False),
    Column("alert_type", Text, nullable=False),
    Column("enabled", Boolean, nullable=False, server_default=text("true")),
    wei("abs_wei"),
    Column("bps", Integer),
    Column("id", BigInteger, Identity(), nullable=False, unique=True),
    PrimaryKeyConstraint("user_id", "scope_type", "scope_id", "alert_type"),
    CheckConstraint("bps IS NULL OR bps >= 0", name="bps_nonneg"),
    CheckConstraint("scope_type IN ('pool','wallet','user')", name="scope_type_valid"),
    CheckConstraint(
        "alert_type IN ('validator_status','validator_stake','position_change','epoch_close')", name="alert_type_valid"
    ),
    *nonneg("alert_subscription", "abs_wei"),
)

implementation_decision = Table(
    "implementation_decision",
    metadata,
    # Written by the bot (/approve_impl, /reject_impl); the worker applies the newest row per address.
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("address", LargeBinary, nullable=False),
    Column("decision", Text, nullable=False),
    Column("admin_hash", Text, nullable=False),
    TS(name="created_at", nullable=False, server_default=now()),
    CheckConstraint("decision IN ('approved','rejected')", name="decision_valid"),
    bytes_len("address", 20),
    Index("ix_implementation_decision_address", "address", "id"),
)

admin_audit = Table(
    "admin_audit",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("admin_hash", Text, nullable=False),
    Column("action", Text, nullable=False),
    Column("details", JSONB, nullable=False, server_default=text("'{}'::jsonb")),
    TS(name="created_at", nullable=False, server_default=now()),
)

notification_outbox = Table(
    "notification_outbox",
    metadata,
    Column("id", BigInteger, Identity(), primary_key=True),
    Column("dedup_key", Text, nullable=False, unique=True),
    Column("user_id", BigInteger, ForeignKey("tg_user.user_id", ondelete="CASCADE"), nullable=False),
    Column("alert_type", Text, nullable=False),
    Column("payload", JSONB, nullable=False),
    Column("rendered_html", Text, nullable=False),
    Column("plain_text", Text, nullable=False),
    TS(name="created_at", nullable=False, server_default=now()),
    TS(name="not_before", nullable=False, server_default=now()),
    Column("status", Text, nullable=False, server_default=text("'pending'")),
    Column("attempts", Integer, nullable=False, server_default=text("0")),
    TS(name="lease_until"),
    Column("last_error", Text),
    Column("telegram_message_id", BigInteger),
    TS(name="sent_at"),
    Column("plain_only", Boolean, nullable=False, server_default=text("false")),
    CheckConstraint(
        "status IN ('pending','sending','sent','retry','dead','suppressed','uncertain')", name="status_valid"
    ),
    Index("ix_notification_outbox_ready", "not_before", postgresql_where=text("status IN ('pending','retry')")),
    Index("ix_notification_outbox_lease", "lease_until", postgresql_where=text("status = 'sending'")),
)

# ---------------------------------------------------------------- alert pipeline (worker)

epoch_digest = Table(
    "epoch_digest",
    metadata,
    Column("epoch_number", BigInteger, primary_key=True),
    Column("boundary_block", BigInteger),
    Column("status", Text, nullable=False),
    Column("recipients", Integer, nullable=False, server_default=text("0")),
    Column("detail", Text),
    TS(name="decided_at", nullable=False, server_default=now()),
    CheckConstraint("status IN ('emitted','superseded','skipped')", name="status_valid"),
)

CHAIN_TABLES = (
    baseline, contract_implementation, gate_state, sync_cursor, chain_event, epoch, epoch_active_validator,
    validator_reward, pool, pool_snapshot, global_snapshot, pool_participant, wallet_pool_link,
    position_snapshot, withdrawal_request, state_change, dirty_entity,
)
