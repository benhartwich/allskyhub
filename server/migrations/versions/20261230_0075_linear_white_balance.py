"""linear frames of agent 0.1.21: white balance gains to 1, their stacks once more (SPEC §4.15)

Agent 0.1.21 sent the camera's white balance as gains (`frame.wb`), although the raw values
already carried it; whoever stacked put it on a second time. Since 0.1.22 a ZWO camera, the
only one with linear frames, sends 1 and 1. The files themselves are right.

Revision ID: 0075
Revises: 0074
Create Date: 2026-12-30 12:00:00
"""

from collections.abc import Sequence

from alembic import op

revision: str = '0075'
down_revision: str | None = '0074'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Without its row a night is stacked again (devices/linear_stack.py); only while the hub
# still has the frames.
AGAIN = """
DELETE FROM linear_night n
WHERE n.state = 'built' AND n.cleared_at IS NULL AND EXISTS (
  SELECT 1 FROM frame f
  WHERE f.device_id = n.device_id AND f.night_id = n.night_id AND f.has_linear
    AND jsonb_typeof(f.wb) = 'object' AND f.wb <> '{"red": 1, "blue": 1}'::jsonb
)
"""
GAINS = """
UPDATE frame SET wb = '{"red": 1.0, "blue": 1.0}'::jsonb
WHERE jsonb_typeof(wb) = 'object' AND wb <> '{"red": 1, "blue": 1}'::jsonb
"""


def upgrade() -> None:
    op.execute(AGAIN)  # first: it goes by the old gains
    op.execute(GAINS)


def downgrade() -> None:
    """The old gains were wrong and are not kept."""
