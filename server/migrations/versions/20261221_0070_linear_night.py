"""what became of a night's linear frames on the hub (SPEC §4.15, §5.2)

Revision ID: 0070
Revises: 0069
Create Date: 2026-12-21 16:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0070'
down_revision: str | None = '0069'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'linear_night',
        sa.Column('device_id', sa.String(length=26), nullable=False),
        sa.Column('night_id', sa.String(length=8), nullable=False),
        sa.Column('state', sa.String(length=8), nullable=False),
        sa.Column('frames', sa.Integer(), nullable=False),
        sa.Column('note', sa.String(length=128), nullable=False),
        sa.Column('built_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('cleared_at', sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(['device_id'], ['device.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('device_id', 'night_id'),
    )


def downgrade() -> None:
    op.drop_table('linear_night')
