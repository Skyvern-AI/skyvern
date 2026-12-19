"""Add original_sender to organization_inbound_emails.

Revision ID: 08c8cbdaa578
Revises: 74a070810c89
Create Date: 2026-12-19T22:17:39.772803+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "08c8cbdaa578"
down_revision: Union[str, None] = "74a070810c89"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("organization_inbound_emails", sa.Column("original_sender", sa.Text(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("organization_inbound_emails", "original_sender")
