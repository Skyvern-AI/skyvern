"""add persistent browser session current target

Revision ID: 0f653e4fe026
Revises: 3070d8ff3d33
Create Date: 2026-12-09T16:37:30.576167+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0f653e4fe026"
down_revision: Union[str, None] = "3070d8ff3d33"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("persistent_browser_sessions", sa.Column("current_target_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("persistent_browser_sessions", "current_target_id")
