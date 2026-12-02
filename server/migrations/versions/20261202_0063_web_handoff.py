"""A link from the app into the web pages, for the year in review

Revision ID: 0063
Revises: 0062
Create Date: 2026-12-02 14:00:00
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = '0063'
down_revision: str | None = '0062'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        'web_handoff',
        sa.Column('token_hash', sa.LargeBinary(length=32), nullable=False),
        sa.Column('user_id', sa.Uuid(), nullable=False),
        sa.Column('path', sa.String(length=200), nullable=False),
        sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(['user_id'], ['user_account.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('token_hash'),
    )
    op.create_index('ix_web_handoff_user_id', 'web_handoff', ['user_id'])
    op.create_index('ix_web_handoff_expires_at', 'web_handoff', ['expires_at'])


def downgrade() -> None:
    op.drop_index('ix_web_handoff_expires_at', table_name='web_handoff')
    op.drop_index('ix_web_handoff_user_id', table_name='web_handoff')
    op.drop_table('web_handoff')
