"""a television's own language (roadmap N14)

Revision ID: 0074
Revises: 0073
Create Date: 2026-12-26 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0074'
down_revision: str | None = '0073'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('tv_screen', sa.Column('lang', sa.String(length=2), nullable=True))


def downgrade() -> None:
    op.drop_column('tv_screen', 'lang')
