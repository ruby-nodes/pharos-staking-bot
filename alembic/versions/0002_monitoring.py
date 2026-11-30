"""monitoring: alert subscriptions, outbox delivery, epoch digests, rediscovery

Extends the 0001 baseline (which already created alert_subscription, notification_outbox and admin_audit).

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30 18:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0002'
down_revision: Union[str, None] = '0001'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Short internal ID for callback data (Telegram limits callback data to 64 bytes).
    op.add_column('alert_subscription', sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False))
    op.create_unique_constraint(op.f('uq_alert_subscription_id'), 'alert_subscription', ['id'])
    op.create_check_constraint(op.f('ck_alert_subscription_scope_type_valid'), 'alert_subscription',
                               "scope_type IN ('pool','wallet','user')")
    op.create_check_constraint(op.f('ck_alert_subscription_alert_type_valid'), 'alert_subscription',
                               "alert_type IN ('validator_status','validator_stake','position_change','epoch_close')")

    # Worker rediscovery of tracked wallets is queued through the dirty set.
    op.drop_constraint(op.f('ck_dirty_entity_scope_valid'), 'dirty_entity', type_='check')
    op.create_check_constraint(op.f('ck_dirty_entity_scope_valid'), 'dirty_entity',
                               "scope IN ('pool','wallet','position','global','discovery')")

    # Claimability as of the last reconciliation; a false -> true flip records a state change.
    op.add_column('withdrawal_request', sa.Column('claimable', sa.Boolean(), nullable=True))

    # Outbox delivery: plain-text fallback flag and expired-lease reclaim (decision 5: resend).
    op.add_column('notification_outbox', sa.Column('plain_only', sa.Boolean(), server_default=sa.text('false'),
                                                   nullable=False))
    op.create_index('ix_notification_outbox_lease', 'notification_outbox', ['lease_until'], unique=False,
                    postgresql_where=sa.text("status = 'sending'"))

    op.create_table('epoch_digest',
    sa.Column('epoch_number', sa.BigInteger(), nullable=False),
    sa.Column('boundary_block', sa.BigInteger(), nullable=True),
    sa.Column('status', sa.Text(), nullable=False),
    sa.Column('recipients', sa.Integer(), server_default=sa.text('0'), nullable=False),
    sa.Column('detail', sa.Text(), nullable=True),
    sa.Column('decided_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("status IN ('emitted','superseded','skipped')", name=op.f('ck_epoch_digest_status_valid')),
    sa.PrimaryKeyConstraint('epoch_number', name=op.f('pk_epoch_digest'))
    )

    # An existing M1 database has never evaluated alerts. Start monitoring from now instead of
    # sending every historical change and digest at once.
    op.execute("UPDATE state_change SET evaluated = true WHERE NOT evaluated")
    op.execute(
        "INSERT INTO epoch_digest (epoch_number, boundary_block, status, detail) "
        "SELECT epoch_number, boundary_block, 'skipped', 'before monitoring (migration 0002)' FROM epoch "
        "ON CONFLICT DO NOTHING"
    )
    op.execute(
        "UPDATE withdrawal_request w SET claimable = (w.unlock_epoch IS NOT NULL AND g.current_epoch IS NOT NULL "
        "AND g.current_epoch >= w.unlock_epoch) FROM global_snapshot g WHERE w.status = 'active'"
    )


def downgrade() -> None:
    op.drop_table('epoch_digest')
    op.drop_index('ix_notification_outbox_lease', table_name='notification_outbox',
                  postgresql_where=sa.text("status = 'sending'"))
    op.drop_column('notification_outbox', 'plain_only')
    op.drop_column('withdrawal_request', 'claimable')
    op.execute("DELETE FROM dirty_entity WHERE scope = 'discovery'")
    op.drop_constraint(op.f('ck_dirty_entity_scope_valid'), 'dirty_entity', type_='check')
    op.create_check_constraint(op.f('ck_dirty_entity_scope_valid'), 'dirty_entity',
                               "scope IN ('pool','wallet','position','global')")
    op.drop_constraint(op.f('ck_alert_subscription_alert_type_valid'), 'alert_subscription', type_='check')
    op.drop_constraint(op.f('ck_alert_subscription_scope_type_valid'), 'alert_subscription', type_='check')
    op.drop_constraint(op.f('uq_alert_subscription_id'), 'alert_subscription', type_='unique')
    op.drop_column('alert_subscription', 'id')
