"""Security notices narrowed to a package below a Debian version (SPEC §6.10)

Revision ID: 0061
Revises: 0060
Create Date: 2026-12-01 10:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0061'
down_revision: str | None = '0060'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column('security_notice', sa.Column('package', sa.String(length=64), nullable=True))
    op.add_column(
        'security_notice', sa.Column('package_below', sa.String(length=64), nullable=True)
    )


def downgrade() -> None:
    op.drop_column('security_notice', 'package_below')
    op.drop_column('security_notice', 'package')
