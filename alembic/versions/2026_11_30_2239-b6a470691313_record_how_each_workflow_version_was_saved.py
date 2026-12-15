"""Record how each workflow version was saved.

Revision ID: b6a470691313
Revises: d10cca45ffbc
Create Date: 2026-11-30T22:39:19.911277+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b6a470691313"
down_revision: Union[str, None] = "d10cca45ffbc"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("workflows", sa.Column("requested_by", sa.String(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("workflows", "requested_by")
