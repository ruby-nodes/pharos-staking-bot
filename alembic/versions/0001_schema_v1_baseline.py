"""schema v1 baseline

Revision ID: 0001
Revises: 
Create Date: 2026-11-30 16:05:56.647021

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0001'
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('admin_audit',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('admin_hash', sa.Text(), nullable=False),
    sa.Column('action', sa.Text(), nullable=False),
    sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_admin_audit'))
    )
    op.create_table('baseline',
    sa.Column('id', sa.SmallInteger(), server_default=sa.text('1'), nullable=False),
    sa.Column('block_number', sa.BigInteger(), nullable=False),
    sa.Column('block_hash', sa.LargeBinary(), nullable=False),
    sa.Column('block_timestamp', postgresql.TIMESTAMP(timezone=True), nullable=False),
    sa.Column('implementation', sa.LargeBinary(), nullable=False),
    sa.Column('abi_sha256', sa.Text(), nullable=False),
    sa.Column('lookback_from', sa.BigInteger(), nullable=True),
    sa.Column('lookback_to', sa.BigInteger(), nullable=True),
    sa.Column('last_epoch_found', sa.BigInteger(), nullable=True),
    sa.Column('statement', sa.Text(), nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('id = 1', name=op.f('ck_baseline_single_row')),
    sa.CheckConstraint('octet_length(block_hash) = 32', name=op.f('ck_baseline_block_hash_len')),
    sa.CheckConstraint('octet_length(implementation) = 20', name=op.f('ck_baseline_implementation_len')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_baseline'))
    )
    op.create_table('chain_event',
    sa.Column('block_number', sa.BigInteger(), nullable=False),
    sa.Column('log_index', sa.Integer(), nullable=False),
    sa.Column('tx_hash', sa.LargeBinary(), nullable=False),
    sa.Column('tx_index', sa.Integer(), nullable=False),
    sa.Column('block_hash', sa.LargeBinary(), nullable=False),
    sa.Column('topic0', sa.LargeBinary(), nullable=True),
    sa.Column('event_name', sa.Text(), nullable=False),
    sa.Column('pool_id', sa.LargeBinary(), nullable=True),
    sa.Column('address', sa.LargeBinary(), nullable=True),
    sa.Column('epoch', sa.BigInteger(), nullable=True),
    sa.Column('args', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('raw_topics', postgresql.ARRAY(sa.LargeBinary()), nullable=False),
    sa.Column('raw_data', sa.LargeBinary(), nullable=False),
    sa.Column('decode_error', sa.Text(), nullable=True),
    sa.Column('implementation', sa.LargeBinary(), nullable=False),
    sa.Column('inserted_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.PrimaryKeyConstraint('block_number', 'log_index', name=op.f('pk_chain_event'))
    )
    op.create_index('ix_chain_event_address', 'chain_event', ['address', 'block_number'], unique=False)
    op.create_index('ix_chain_event_name', 'chain_event', ['event_name', 'block_number'], unique=False)
    op.create_index('ix_chain_event_pool', 'chain_event', ['pool_id', 'block_number'], unique=False)
    op.create_table('component_heartbeat',
    sa.Column('component', sa.Text(), nullable=False),
    sa.Column('beat_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('last_success', postgresql.TIMESTAMP(timezone=True), nullable=True),
    sa.Column('last_error_at', postgresql.TIMESTAMP(timezone=True), nullable=True),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('details', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.PrimaryKeyConstraint('component', name=op.f('pk_component_heartbeat'))
    )
    op.create_table('contract_implementation',
    sa.Column('address', sa.LargeBinary(), nullable=False),
    sa.Column('first_seen_block', sa.BigInteger(), nullable=True),
    sa.Column('upgrade_tx', sa.LargeBinary(), nullable=True),
    sa.Column('abi_sha256', sa.Text(), nullable=False),
    sa.Column('gate_status', sa.Text(), nullable=False),
    sa.Column('conformance_report', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('approved_by', sa.Text(), nullable=True),
    sa.Column('approved_at', postgresql.TIMESTAMP(timezone=True), nullable=True),
    sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("gate_status IN ('unknown','probing','structurally_ok','approved','rejected')", name=op.f('ck_contract_implementation_gate_status_valid')),
    sa.CheckConstraint('octet_length(address) = 20', name=op.f('ck_contract_implementation_address_len')),
    sa.PrimaryKeyConstraint('address', name=op.f('pk_contract_implementation'))
    )
    op.create_table('dirty_entity',
    sa.Column('scope', sa.Text(), nullable=False),
    sa.Column('entity_id', sa.LargeBinary(), nullable=False),
    sa.Column('since_block', sa.BigInteger(), nullable=False),
    sa.CheckConstraint("scope IN ('pool','wallet','position','global')", name=op.f('ck_dirty_entity_scope_valid')),
    sa.PrimaryKeyConstraint('scope', 'entity_id', name=op.f('pk_dirty_entity'))
    )
    op.create_table('discovery_run',
    sa.Column('address', sa.LargeBinary(), nullable=False),
    sa.Column('writer', sa.Text(), nullable=False),
    sa.Column('as_of_block', sa.BigInteger(), nullable=False),
    sa.Column('as_of_time', postgresql.TIMESTAMP(timezone=True), nullable=False),
    sa.Column('sources', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('classifications', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('ran_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("writer IN ('bot','worker')", name=op.f('ck_discovery_run_writer_valid')),
    sa.PrimaryKeyConstraint('address', 'writer', name=op.f('pk_discovery_run'))
    )
    op.create_table('epoch',
    sa.Column('epoch_number', sa.BigInteger(), nullable=False),
    sa.Column('boundary_block', sa.BigInteger(), nullable=True),
    sa.Column('boundary_timestamp', postgresql.TIMESTAMP(timezone=True), nullable=True),
    sa.Column('total_stake', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('active_count', sa.Integer(), nullable=True),
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('recorded_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("source IN ('event','baseline_read')", name=op.f('ck_epoch_source_valid')),
    sa.CheckConstraint('total_stake >= 0', name=op.f('ck_epoch_total_stake_nonneg')),
    sa.PrimaryKeyConstraint('epoch_number', name=op.f('pk_epoch'))
    )
    op.create_table('gate_state',
    sa.Column('id', sa.SmallInteger(), server_default=sa.text('1'), nullable=False),
    sa.Column('implementation', sa.LargeBinary(), nullable=False),
    sa.Column('is_open', sa.Boolean(), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('upgrade_block', sa.BigInteger(), nullable=True),
    sa.Column('halted', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('halt_reason', sa.Text(), nullable=True),
    sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('id = 1', name=op.f('ck_gate_state_single_row')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_gate_state'))
    )
    op.create_table('global_snapshot',
    sa.Column('id', sa.SmallInteger(), server_default=sa.text('1'), nullable=False),
    sa.Column('as_of_block', sa.BigInteger(), nullable=False),
    sa.Column('as_of_time', postgresql.TIMESTAMP(timezone=True), nullable=False),
    sa.Column('availability', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('last_known', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('current_epoch', sa.BigInteger(), nullable=True),
    sa.Column('paused', sa.Boolean(), nullable=True),
    sa.Column('total_stake', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('commission_scale', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('epoch_duration_ms', sa.BigInteger(), nullable=True),
    sa.Column('chain_config', sa.LargeBinary(), nullable=True),
    sa.Column('implementation', sa.LargeBinary(), nullable=True),
    sa.Column('head_block', sa.BigInteger(), nullable=True),
    sa.Column('finalized_block', sa.BigInteger(), nullable=True),
    sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('commission_scale >= 0', name=op.f('ck_global_snapshot_commission_scale_nonneg')),
    sa.CheckConstraint('id = 1', name=op.f('ck_global_snapshot_single_row')),
    sa.CheckConstraint('total_stake >= 0', name=op.f('ck_global_snapshot_total_stake_nonneg')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_global_snapshot'))
    )
    op.create_table('pool',
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('ref', sa.Integer(), sa.Identity(always=False), nullable=False),
    sa.Column('sources', postgresql.ARRAY(sa.Text()), nullable=False),
    sa.Column('pool_exists', sa.Boolean(), nullable=True),
    sa.Column('first_seen_block', sa.BigInteger(), nullable=True),
    sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('octet_length(pool_id) = 32', name=op.f('ck_pool_pool_id_len')),
    sa.PrimaryKeyConstraint('pool_id', name=op.f('pk_pool')),
    sa.UniqueConstraint('ref', name=op.f('uq_pool_ref'))
    )
    op.create_table('pool_participant',
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('address', sa.LargeBinary(), nullable=False),
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('first_seen_block', sa.BigInteger(), nullable=False),
    sa.Column('last_seen_block', sa.BigInteger(), nullable=False),
    sa.Column('listed', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.PrimaryKeyConstraint('pool_id', 'address', name=op.f('pk_pool_participant'))
    )
    op.create_index('ix_pool_participant_address', 'pool_participant', ['address'], unique=False)
    op.create_table('position_snapshot',
    sa.Column('address', sa.LargeBinary(), nullable=False),
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('as_of_block', sa.BigInteger(), nullable=False),
    sa.Column('as_of_time', postgresql.TIMESTAMP(timezone=True), nullable=False),
    sa.Column('availability', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('last_known', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('stake', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('principal_stake', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('pending_amount', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('activation_epoch', sa.BigInteger(), nullable=True),
    sa.Column('can_activate_now', sa.Boolean(), nullable=True),
    sa.Column('effective_stake', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('unclaimed_reward', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('classification', sa.Text(), nullable=True),
    sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('effective_stake >= 0', name=op.f('ck_position_snapshot_effective_stake_nonneg')),
    sa.CheckConstraint('pending_amount >= 0', name=op.f('ck_position_snapshot_pending_amount_nonneg')),
    sa.CheckConstraint('principal_stake >= 0', name=op.f('ck_position_snapshot_principal_stake_nonneg')),
    sa.CheckConstraint('stake >= 0', name=op.f('ck_position_snapshot_stake_nonneg')),
    sa.CheckConstraint('unclaimed_reward >= 0', name=op.f('ck_position_snapshot_unclaimed_reward_nonneg')),
    sa.PrimaryKeyConstraint('address', 'pool_id', name=op.f('pk_position_snapshot'))
    )
    op.create_table('state_change',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('change_key', sa.Text(), nullable=False),
    sa.Column('scope', sa.Text(), nullable=False),
    sa.Column('scope_id', sa.Text(), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('old_value', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('new_value', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('from_block', sa.BigInteger(), nullable=True),
    sa.Column('to_block', sa.BigInteger(), nullable=False),
    sa.Column('evaluated', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("scope IN ('pool','position','global','withdrawal')", name=op.f('ck_state_change_scope_valid')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_state_change')),
    sa.UniqueConstraint('change_key', name=op.f('uq_state_change_change_key'))
    )
    op.create_index('ix_state_change_unevaluated', 'state_change', ['id'], unique=False, postgresql_where=sa.text('NOT evaluated'))
    op.create_table('sync_cursor',
    sa.Column('name', sa.Text(), nullable=False),
    sa.Column('last_block', sa.BigInteger(), nullable=False),
    sa.Column('block_hash', sa.LargeBinary(), nullable=False),
    sa.Column('block_timestamp', postgresql.TIMESTAMP(timezone=True), nullable=True),
    sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('last_block >= 0', name=op.f('ck_sync_cursor_last_block_nonneg')),
    sa.PrimaryKeyConstraint('name', name=op.f('pk_sync_cursor'))
    )
    op.create_table('tg_user',
    sa.Column('user_id', sa.BigInteger(), autoincrement=False, nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('blocked_at', postgresql.TIMESTAMP(timezone=True), nullable=True),
    sa.Column('settings', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.PrimaryKeyConstraint('user_id', name=op.f('pk_tg_user'))
    )
    op.create_table('validator_reward',
    sa.Column('epoch_number', sa.BigInteger(), nullable=False),
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('owner', sa.LargeBinary(), nullable=False),
    sa.Column('block_number', sa.BigInteger(), nullable=False),
    sa.Column('base_reward', sa.Numeric(precision=78, scale=0), nullable=False),
    sa.Column('fee_reward', sa.Numeric(precision=78, scale=0), nullable=False),
    sa.Column('total_reward', sa.Numeric(precision=78, scale=0), nullable=False),
    sa.CheckConstraint('base_reward >= 0', name=op.f('ck_validator_reward_base_reward_nonneg')),
    sa.CheckConstraint('fee_reward >= 0', name=op.f('ck_validator_reward_fee_reward_nonneg')),
    sa.CheckConstraint('total_reward >= 0', name=op.f('ck_validator_reward_total_reward_nonneg')),
    sa.PrimaryKeyConstraint('epoch_number', 'pool_id', name=op.f('pk_validator_reward'))
    )
    op.create_table('wallet_pool_link',
    sa.Column('address', sa.LargeBinary(), nullable=False),
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('source', sa.Text(), nullable=False),
    sa.Column('as_of_block', sa.BigInteger(), nullable=False),
    sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("source ~ '^(bot|worker)[:]s[1-6]$'", name=op.f('ck_wallet_pool_link_source_valid')),
    sa.PrimaryKeyConstraint('address', 'pool_id', 'source', name=op.f('pk_wallet_pool_link'))
    )
    op.create_table('withdrawal_request',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('kind', sa.Text(), nullable=False),
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('address', sa.LargeBinary(), nullable=False),
    sa.Column('request_id', sa.Numeric(precision=78, scale=0), nullable=False),
    sa.Column('amount', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('principal_amount', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('reward_amount', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('unlock_epoch', sa.BigInteger(), nullable=True),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('queued_block', sa.BigInteger(), nullable=True),
    sa.Column('queued_log_index', sa.Integer(), nullable=True),
    sa.Column('queued_tx', sa.LargeBinary(), nullable=True),
    sa.Column('first_seen_block', sa.BigInteger(), nullable=False),
    sa.Column('last_seen_block', sa.BigInteger(), nullable=False),
    sa.Column('closed_block', sa.BigInteger(), nullable=True),
    sa.CheckConstraint("kind IN ('v5','legacy')", name=op.f('ck_withdrawal_request_kind_valid')),
    sa.CheckConstraint("status IN ('active','claimed','disappeared')", name=op.f('ck_withdrawal_request_status_valid')),
    sa.CheckConstraint('amount >= 0', name=op.f('ck_withdrawal_request_amount_nonneg')),
    sa.CheckConstraint('principal_amount >= 0', name=op.f('ck_withdrawal_request_principal_amount_nonneg')),
    sa.CheckConstraint('request_id >= 0', name=op.f('ck_withdrawal_request_request_id_nonneg')),
    sa.CheckConstraint('reward_amount >= 0', name=op.f('ck_withdrawal_request_reward_amount_nonneg')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_withdrawal_request'))
    )
    op.create_index('uq_withdrawal_request_active', 'withdrawal_request', ['pool_id', 'address', 'kind', 'request_id'], unique=True, postgresql_where=sa.text("status = 'active'"))
    op.create_table('alert_subscription',
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('scope_type', sa.Text(), nullable=False),
    sa.Column('scope_id', sa.LargeBinary(), nullable=False),
    sa.Column('alert_type', sa.Text(), nullable=False),
    sa.Column('enabled', sa.Boolean(), server_default=sa.text('true'), nullable=False),
    sa.Column('abs_wei', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('bps', sa.Integer(), nullable=True),
    sa.CheckConstraint('abs_wei >= 0', name=op.f('ck_alert_subscription_abs_wei_nonneg')),
    sa.CheckConstraint('bps IS NULL OR bps >= 0', name=op.f('ck_alert_subscription_bps_nonneg')),
    sa.ForeignKeyConstraint(['user_id'], ['tg_user.user_id'], name=op.f('fk_alert_subscription_user_id_tg_user'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'scope_type', 'scope_id', 'alert_type', name=op.f('pk_alert_subscription'))
    )
    op.create_table('epoch_active_validator',
    sa.Column('epoch_number', sa.BigInteger(), nullable=False),
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('position', sa.Integer(), nullable=False),
    sa.ForeignKeyConstraint(['epoch_number'], ['epoch.epoch_number'], name=op.f('fk_epoch_active_validator_epoch_number_epoch'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('epoch_number', 'pool_id', name=op.f('pk_epoch_active_validator'))
    )
    op.create_table('notification_outbox',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('dedup_key', sa.Text(), nullable=False),
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('alert_type', sa.Text(), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('rendered_html', sa.Text(), nullable=False),
    sa.Column('plain_text', sa.Text(), nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('not_before', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('status', sa.Text(), server_default=sa.text("'pending'"), nullable=False),
    sa.Column('attempts', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('lease_until', postgresql.TIMESTAMP(timezone=True), nullable=True),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('telegram_message_id', sa.BigInteger(), nullable=True),
    sa.Column('sent_at', postgresql.TIMESTAMP(timezone=True), nullable=True),
    sa.CheckConstraint("status IN ('pending','sending','sent','retry','dead','suppressed','uncertain')", name=op.f('ck_notification_outbox_status_valid')),
    sa.ForeignKeyConstraint(['user_id'], ['tg_user.user_id'], name=op.f('fk_notification_outbox_user_id_tg_user'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_notification_outbox')),
    sa.UniqueConstraint('dedup_key', name=op.f('uq_notification_outbox_dedup_key'))
    )
    op.create_index('ix_notification_outbox_ready', 'notification_outbox', ['not_before'], unique=False, postgresql_where=sa.text("status IN ('pending','retry')"))
    op.create_table('pool_snapshot',
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('as_of_block', sa.BigInteger(), nullable=False),
    sa.Column('as_of_time', postgresql.TIMESTAMP(timezone=True), nullable=False),
    sa.Column('availability', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('last_known', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'{}'::jsonb"), nullable=False),
    sa.Column('description', sa.Text(), nullable=True),
    sa.Column('endpoint', sa.Text(), nullable=True),
    sa.Column('owner', sa.LargeBinary(), nullable=True),
    sa.Column('raw_status', sa.SmallInteger(), nullable=True),
    sa.Column('derived_status', sa.Text(), nullable=True),
    sa.Column('total_stake', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('stake_snapshot', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('pending_withdraw_stake', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('pending_withdraw_window', sa.Integer(), nullable=True),
    sa.Column('pending_owner', sa.LargeBinary(), nullable=True),
    sa.Column('is_pending_update', sa.Boolean(), nullable=True),
    sa.Column('commission_rate', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('pending_commission_rate', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('pending_commission_epoch', sa.BigInteger(), nullable=True),
    sa.Column('delegation_enabled', sa.Boolean(), nullable=True),
    sa.Column('delegator_count', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('listed_delegator_count', sa.Integer(), nullable=True),
    sa.Column('owner_reward', sa.Numeric(precision=78, scale=0), nullable=True),
    sa.Column('updated_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('commission_rate >= 0', name=op.f('ck_pool_snapshot_commission_rate_nonneg')),
    sa.CheckConstraint('delegator_count >= 0', name=op.f('ck_pool_snapshot_delegator_count_nonneg')),
    sa.CheckConstraint('owner_reward >= 0', name=op.f('ck_pool_snapshot_owner_reward_nonneg')),
    sa.CheckConstraint('pending_commission_rate >= 0', name=op.f('ck_pool_snapshot_pending_commission_rate_nonneg')),
    sa.CheckConstraint('pending_withdraw_stake >= 0', name=op.f('ck_pool_snapshot_pending_withdraw_stake_nonneg')),
    sa.CheckConstraint('stake_snapshot >= 0', name=op.f('ck_pool_snapshot_stake_snapshot_nonneg')),
    sa.CheckConstraint('total_stake >= 0', name=op.f('ck_pool_snapshot_total_stake_nonneg')),
    sa.ForeignKeyConstraint(['pool_id'], ['pool.pool_id'], name=op.f('fk_pool_snapshot_pool_id_pool'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('pool_id', name=op.f('pk_pool_snapshot'))
    )
    op.create_table('wallet_pool_manual',
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('address', sa.LargeBinary(), nullable=False),
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('octet_length(address) = 20', name=op.f('ck_wallet_pool_manual_address_len')),
    sa.CheckConstraint('octet_length(pool_id) = 32', name=op.f('ck_wallet_pool_manual_pool_id_len')),
    sa.ForeignKeyConstraint(['user_id'], ['tg_user.user_id'], name=op.f('fk_wallet_pool_manual_user_id_tg_user'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'address', 'pool_id', name=op.f('pk_wallet_pool_manual'))
    )
    op.create_table('watch_validator',
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('pool_id', sa.LargeBinary(), nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('octet_length(pool_id) = 32', name=op.f('ck_watch_validator_pool_id_len')),
    sa.ForeignKeyConstraint(['user_id'], ['tg_user.user_id'], name=op.f('fk_watch_validator_user_id_tg_user'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'pool_id', name=op.f('pk_watch_validator'))
    )
    op.create_table('watch_wallet',
    sa.Column('user_id', sa.BigInteger(), nullable=False),
    sa.Column('address', sa.LargeBinary(), nullable=False),
    sa.Column('label', sa.Text(), nullable=True),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint('label IS NULL OR char_length(label) <= 32', name=op.f('ck_watch_wallet_label_len')),
    sa.CheckConstraint('octet_length(address) = 20', name=op.f('ck_watch_wallet_address_len')),
    sa.ForeignKeyConstraint(['user_id'], ['tg_user.user_id'], name=op.f('fk_watch_wallet_user_id_tg_user'), ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id', 'address', name=op.f('pk_watch_wallet'))
    )


def downgrade() -> None:
    op.drop_table('watch_wallet')
    op.drop_table('watch_validator')
    op.drop_table('wallet_pool_manual')
    op.drop_table('pool_snapshot')
    op.drop_index('ix_notification_outbox_ready', table_name='notification_outbox', postgresql_where=sa.text("status IN ('pending','retry')"))
    op.drop_table('notification_outbox')
    op.drop_table('epoch_active_validator')
    op.drop_table('alert_subscription')
    op.drop_index('uq_withdrawal_request_active', table_name='withdrawal_request', postgresql_where=sa.text("status = 'active'"))
    op.drop_table('withdrawal_request')
    op.drop_table('wallet_pool_link')
    op.drop_table('validator_reward')
    op.drop_table('tg_user')
    op.drop_table('sync_cursor')
    op.drop_index('ix_state_change_unevaluated', table_name='state_change', postgresql_where=sa.text('NOT evaluated'))
    op.drop_table('state_change')
    op.drop_table('position_snapshot')
    op.drop_index('ix_pool_participant_address', table_name='pool_participant')
    op.drop_table('pool_participant')
    op.drop_table('pool')
    op.drop_table('global_snapshot')
    op.drop_table('gate_state')
    op.drop_table('epoch')
    op.drop_table('discovery_run')
    op.drop_table('dirty_entity')
    op.drop_table('contract_implementation')
    op.drop_table('component_heartbeat')
    op.drop_index('ix_chain_event_pool', table_name='chain_event')
    op.drop_index('ix_chain_event_name', table_name='chain_event')
    op.drop_index('ix_chain_event_address', table_name='chain_event')
    op.drop_table('chain_event')
    op.drop_table('baseline')
    op.drop_table('admin_audit')
