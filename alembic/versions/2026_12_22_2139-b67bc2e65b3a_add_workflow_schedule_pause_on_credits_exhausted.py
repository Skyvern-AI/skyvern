"""add workflow schedule pause on credits exhausted

Revision ID: b67bc2e65b3a
Revises: dca0c5a118de
Create Date: 2026-12-22T21:39:53.010720+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b67bc2e65b3a"
down_revision: Union[str, None] = "dca0c5a118de"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "workflow_schedules",
        sa.Column("pause_on_credits_exhausted", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("workflow_schedules", "pause_on_credits_exhausted")
