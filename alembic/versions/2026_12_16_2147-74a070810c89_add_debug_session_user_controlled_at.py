"""add debug session user_controlled_at

Revision ID: 74a070810c89
Revises: 5163bc4dabd3
Create Date: 2026-12-16T21:47:01.873097+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "74a070810c89"
down_revision: Union[str, None] = "5163bc4dabd3"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("debug_sessions", sa.Column("user_controlled_at", sa.DateTime(), nullable=True))


def downgrade() -> None:
    op.drop_column("debug_sessions", "user_controlled_at")
