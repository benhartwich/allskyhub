"""Rain notice (roadmap R1, SPEC §7.13)

Revision ID: 0066
Revises: 0065
Create Date: 2026-12-04 20:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0066'
down_revision: str | None = '0065'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        'user_account', sa.Column('notify_rain', sa.Boolean(), server_default='false', nullable=False)
    )
    op.add_column('device', sa.Column('rain_notified_at', sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column('device', 'rain_notified_at')
    op.drop_column('user_account', 'notify_rain')
