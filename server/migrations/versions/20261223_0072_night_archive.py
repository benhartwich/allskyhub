"""favourite nights and notes on nights (roadmap N13)

Revision ID: 0072
Revises: 0071
Create Date: 2026-12-23 15:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0072'
down_revision: str | None = '0071'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'night_favorite',
        sa.Column('device_id', sa.String(length=26), nullable=False),
        sa.Column('night_id', sa.String(length=8), nullable=False),
        sa.Column('picture', sa.String(length=128), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['device_id'], ['device.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('device_id', 'night_id'),
    )
    op.create_table(
        'night_note',
        sa.Column('device_id', sa.String(length=26), nullable=False),
        sa.Column('night_id', sa.String(length=8), nullable=False),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('text', sa.String(length=500), nullable=False),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
        sa.ForeignKeyConstraint(['device_id'], ['device.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['user_account.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('device_id', 'night_id', 'user_id'),
    )


def downgrade() -> None:
    op.drop_table('night_note')
    op.drop_table('night_favorite')
