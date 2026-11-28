"""Read-only keys for other apps such as bortle (api/read.py, Benjamin 2026-11-28)

Revision ID: 0059
Revises: 0058
Create Date: 2026-11-28 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0059'
down_revision: str | None = '0058'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'read_key',
        sa.Column('token_hash', sa.LargeBinary(length=32), nullable=False),
        sa.Column('device_id', sa.String(length=26), nullable=False),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('label', sa.String(length=60), server_default='', nullable=False),
        sa.Column('prefix', sa.String(length=8), server_default='', nullable=False),
        sa.Column(
            'created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('last_used_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['device_id'], ['device.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['user_account.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('token_hash'),
    )
    op.create_index('ix_read_key_device_id', 'read_key', ['device_id'])


def downgrade() -> None:
    op.drop_index('ix_read_key_device_id', table_name='read_key')
    op.drop_table('read_key')
