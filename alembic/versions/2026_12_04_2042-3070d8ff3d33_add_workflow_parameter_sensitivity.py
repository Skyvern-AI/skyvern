"""Add workflow parameter sensitivity.

Revision ID: 3070d8ff3d33
Revises: 0fb71f5a3c2a
Create Date: 2026-12-04T20:42:01.266382+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3070d8ff3d33"
down_revision: Union[str, None] = "0fb71f5a3c2a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column(
        "workflow_parameters",
        sa.Column("sensitivity", sa.String(), nullable=False, server_default="permissive"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("workflow_parameters", "sensitivity")
