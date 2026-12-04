"""New points of light seen by several cameras (roadmap H7)

Revision ID: 0065
Revises: 0064
Create Date: 2026-12-04 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0065'
down_revision: str | None = '0064'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'network_transient',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('night_id', sa.String(length=8), nullable=False),
        sa.Column('ra_deg', sa.Float(), nullable=False),
        sa.Column('dec_deg', sa.Float(), nullable=False),
        sa.Column('mag', sa.Float(), nullable=True),
        sa.Column(
            'sightings',
            postgresql.JSONB(astext_type=sa.Text()),
            server_default='[]',
            nullable=False,
        ),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
        sa.Column('notified_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )
    op.create_index('ix_network_transient_night_id', 'network_transient', ['night_id'])


def downgrade() -> None:
    op.drop_index('ix_network_transient_night_id', table_name='network_transient')
    op.drop_table('network_transient')
