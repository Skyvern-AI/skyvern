"""Add identifier_instruction to organization_forwarding_addresses.

Revision ID: dca0c5a118de
Revises: 08c8cbdaa578
Create Date: 2026-12-19T22:17:39.774634+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "dca0c5a118de"
down_revision: Union[str, None] = "08c8cbdaa578"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("organization_forwarding_addresses", sa.Column("identifier_instruction", sa.Text(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("organization_forwarding_addresses", "identifier_instruction")
