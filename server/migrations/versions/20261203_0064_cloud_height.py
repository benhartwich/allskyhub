"""Cloud base heights from camera pairs (roadmap N10)

Revision ID: 0064
Revises: 0063
Create Date: 2026-12-03 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0064'
down_revision: str | None = '0063'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'cloud_height',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('device_a', sa.String(length=26), nullable=False),
        sa.Column('device_b', sa.String(length=26), nullable=False),
        sa.Column('at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('status', sa.String(length=24), nullable=False),
        sa.Column('baseline_km', sa.Float(), nullable=False),
        sa.Column('height_km', sa.Float(), nullable=True),
        sa.Column('spread_km', sa.Float(), nullable=True),
        sa.Column(
            'result',
            postgresql.JSONB(astext_type=sa.Text()),
            server_default='{}',
            nullable=False,
        ),
        sa.ForeignKeyConstraint(['device_a'], ['device.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['device_b'], ['device.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_cloud_height_device_a', 'cloud_height', ['device_a'])
    op.create_index('ix_cloud_height_device_b', 'cloud_height', ['device_b'])
    op.create_index('ix_cloud_height_at', 'cloud_height', ['at'])


def downgrade() -> None:
    op.drop_index('ix_cloud_height_at', table_name='cloud_height')
    op.drop_index('ix_cloud_height_device_b', table_name='cloud_height')
    op.drop_index('ix_cloud_height_device_a', table_name='cloud_height')
    op.drop_table('cloud_height')
