"""Security notices to the owners of affected cameras (devices/security.py, Benjamin 2026-11-30)

Revision ID: 0060
Revises: 0059
Create Date: 2026-11-30 22:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0060'
down_revision: str | None = '0059'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'security_notice',
        sa.Column('id', sa.Uuid(), nullable=False),
        sa.Column('title_de', sa.String(length=120), nullable=False),
        sa.Column('title_en', sa.String(length=120), nullable=False),
        sa.Column('body_de', sa.Text(), nullable=False),
        sa.Column('body_en', sa.Text(), nullable=False),
        sa.Column('target', sa.String(length=16), server_default='all', nullable=False),
        sa.Column('below_version', sa.String(length=64), nullable=True),
        sa.Column('software', sa.String(length=16), nullable=True),
        sa.Column('created_by', sa.String(length=254), nullable=False),
        sa.Column(
            'created_at', sa.DateTime(timezone=True), server_default=sa.text('now()'),
            nullable=False,
        ),
        sa.Column('sent_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('recipients', sa.Integer(), server_default='0', nullable=False),
        sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint('id'),
    )


def downgrade() -> None:
    op.drop_table('security_notice')
