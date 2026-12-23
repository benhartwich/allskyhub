"""rules of one's own for notifications (roadmap N12)

Revision ID: 0071
Revises: 0070
Create Date: 2026-12-23 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0071'
down_revision: str | None = '0070'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'notify_rule',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('device_id', sa.String(length=26), nullable=False),
        sa.Column('name', sa.String(length=60), nullable=False),
        sa.Column('enabled', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('spec', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column('by_push', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('by_mail', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('webhook', sa.String(length=500), nullable=True),
        sa.Column('webhook_format', sa.String(length=8), server_default='json', nullable=False),
        sa.Column('webhook_problem', sa.String(length=16), nullable=True),
        sa.Column('last_night', sa.String(length=8), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['user_account.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['device_id'], ['device.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index(op.f('ix_notify_rule_user_id'), 'notify_rule', ['user_id'])


def downgrade() -> None:
    op.drop_index(op.f('ix_notify_rule_user_id'), table_name='notify_rule')
    op.drop_table('notify_rule')
