"""add workflow schedule desktop machine

Revision ID: b1f527289d48
Revises: 0f653e4fe026
Create Date: 2026-12-10T12:52:33.041614+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "b1f527289d48"
down_revision: Union[str, None] = "0f653e4fe026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("workflow_schedules", sa.Column("desktop_machine_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("workflow_schedules", "desktop_machine_id")
