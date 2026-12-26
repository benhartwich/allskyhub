"""televisions connected by a code (roadmap N14)

Revision ID: 0073
Revises: 0072
Create Date: 2026-12-26 16:30:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0073'
down_revision: str | None = '0072'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'tv_screen',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('token_hash', sa.LargeBinary(length=32), nullable=False),
        sa.Column('code', sa.String(length=6), nullable=True),
        sa.Column('code_expires', sa.DateTime(timezone=True), nullable=True),
        sa.Column('user_id', sa.Uuid(), nullable=True),
        sa.Column('device_id', sa.String(length=26), nullable=True),
        sa.Column('name', sa.String(length=60), server_default='', nullable=False),
        sa.Column('events', sa.Boolean(), server_default='true', nullable=False),
        sa.Column('red', sa.Boolean(), server_default='false', nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.Column('last_seen_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['device_id'], ['device.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['user_account.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code', name='uq_tv_screen_code'),
        sa.UniqueConstraint('token_hash', name='uq_tv_screen_token_hash'),
    )
    op.create_index('ix_tv_screen_user_id', 'tv_screen', ['user_id'])


def downgrade() -> None:
    op.drop_table('tv_screen')
