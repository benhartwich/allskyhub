"""Widget keys for Home Assistant (roadmap R3)

Revision ID: 0067
Revises: 0066
Create Date: 2026-12-04 22:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0067'
down_revision: str | None = '0066'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'widget_token',
        sa.Column('purpose', sa.String(length=20), server_default='widget', nullable=False),
    )


def downgrade() -> None:
    op.drop_column('widget_token', 'purpose')
