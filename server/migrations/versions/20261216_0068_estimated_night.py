"""Estimated clear hours of nights without measurements (SPEC §6.3 night_estimate)

Revision ID: 0068
Revises: 0067
Create Date: 2026-12-16 09:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0068'
down_revision: str | None = '0067'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'estimated_night',
        sa.Column('device_id', sa.String(length=26), nullable=False),
        sa.Column('night_id', sa.String(length=8), nullable=False),
        sa.Column('clear_hours', sa.Float(), nullable=True),
        sa.Column('method', sa.String(length=32), nullable=False),
        sa.Column(
            'updated_at',
            sa.DateTime(timezone=True),
            server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(['device_id'], ['device.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('device_id', 'night_id'),
    )


def downgrade() -> None:
    op.drop_table('estimated_night')
