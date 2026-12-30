"""the hub's stacks of linear frames once more, with clouds weighted (SPEC §5.2 "On the hub")

Without its row a night is stacked again (devices/linear_stack.py); only while the hub
still has every frame of it.

Revision ID: 0076
Revises: 0075
Create Date: 2026-12-30 15:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = '0076'
down_revision: str | None = '0075'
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
    op.execute(AGAIN)


def downgrade() -> None:
    """Nothing to undo: the stacks are products like any other."""
