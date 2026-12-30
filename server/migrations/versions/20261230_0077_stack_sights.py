"""what a deep stack shows (SPEC §5.2 "What it shows")

The hub's stacks whose linear frames are still here are built once more, so they get it.

Revision ID: 0077
Revises: 0076
Create Date: 2026-12-30 18:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = '0077'
down_revision: str | None = '0076'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AGAIN = """
DELETE FROM linear_night n
WHERE n.state = 'built' AND n.cleared_at IS NULL AND EXISTS (
  SELECT 1 FROM frame f
  WHERE f.device_id = n.device_id AND f.night_id = n.night_id AND f.has_linear
)
"""


def upgrade() -> None:
    op.add_column(
        'linear_night',
        sa.Column('sights', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.execute(AGAIN)


def downgrade() -> None:
    op.drop_column('linear_night', 'sights')
