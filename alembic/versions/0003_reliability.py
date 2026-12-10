"""reliability: persisted implementation decisions, alert block times

Admin approvals and rejections of contract implementations are stored in the database (the bot writes
implementation_decision, the worker applies the newest row per address to contract_implementation), so
approval no longer depends on editing APPROVED_IMPLEMENTATIONS. state_change.block_time lets the rule
evaluator drop alerts older than MAX_ALERT_AGE_S (decision 4).

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-30 21:00:00

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = '0003'
down_revision: Union[str, None] = '0002'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('implementation_decision',
    sa.Column('id', sa.BigInteger(), sa.Identity(always=False), nullable=False),
    sa.Column('address', sa.LargeBinary(), nullable=False),
    sa.Column('decision', sa.Text(), nullable=False),
    sa.Column('admin_hash', sa.Text(), nullable=False),
    sa.Column('created_at', postgresql.TIMESTAMP(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.CheckConstraint("decision IN ('approved','rejected')", name=op.f('ck_implementation_decision_decision_valid')),
    sa.CheckConstraint('octet_length(address) = 20', name=op.f('ck_implementation_decision_address_len')),
    sa.PrimaryKeyConstraint('id', name=op.f('pk_implementation_decision'))
    )
    op.create_index('ix_implementation_decision_address', 'implementation_decision', ['address', 'id'], unique=False)

    op.add_column('contract_implementation', sa.Column('decision', sa.Text(), nullable=True))
    op.add_column('contract_implementation', sa.Column('decided_by', sa.Text(), nullable=True))
    op.add_column('contract_implementation', sa.Column('decided_at', postgresql.TIMESTAMP(timezone=True), nullable=True))
    op.add_column('contract_implementation', sa.Column('decision_id', sa.BigInteger(), nullable=True))
    op.create_check_constraint(op.f('ck_contract_implementation_decision_valid'), 'contract_implementation',
                               "decision IS NULL OR decision IN ('approved','rejected')")

    # Existing rows have no block time; the evaluator treats NULL as fresh, so nothing already queued is dropped.
    op.add_column('state_change', sa.Column('block_time', postgresql.TIMESTAMP(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('state_change', 'block_time')
    op.drop_constraint(op.f('ck_contract_implementation_decision_valid'), 'contract_implementation', type_='check')
    op.drop_column('contract_implementation', 'decision_id')
    op.drop_column('contract_implementation', 'decided_at')
    op.drop_column('contract_implementation', 'decided_by')
    op.drop_column('contract_implementation', 'decision')
    op.drop_index('ix_implementation_decision_address', table_name='implementation_decision')
    op.drop_table('implementation_decision')
