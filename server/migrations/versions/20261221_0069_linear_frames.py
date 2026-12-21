"""linear frames for the deep stack on the hub (SPEC §4.15)

Revision ID: 0069
Revises: 0068
Create Date: 2026-12-21 12:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0069'
down_revision: str | None = '0068'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'device', sa.Column('stack_linear', sa.Boolean(), server_default='false', nullable=False)
    )
    op.add_column('frame', sa.Column('bad', sa.String(length=8), nullable=True))
    op.add_column(
        'frame', sa.Column('linear', sa.Boolean(), server_default='false', nullable=False)
    )
    op.add_column(
        'frame', sa.Column('has_linear', sa.Boolean(), server_default='false', nullable=False)
    )
    op.add_column('frame', sa.Column('wb', postgresql.JSONB(astext_type=sa.Text()), nullable=True))


def downgrade() -> None:
    op.drop_column('frame', 'wb')
    op.drop_column('frame', 'has_linear')
    op.drop_column('frame', 'linear')
    op.drop_column('frame', 'bad')
    op.drop_column('device', 'stack_linear')
