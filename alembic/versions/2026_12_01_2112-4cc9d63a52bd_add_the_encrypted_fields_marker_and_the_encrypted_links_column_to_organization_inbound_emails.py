"""Add the encrypted-fields marker and the encrypted links column to organization_inbound_emails.

Revision ID: 4cc9d63a52bd
Revises: b6a470691313
Create Date: 2026-12-01T21:12:57.214901+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4cc9d63a52bd"
down_revision: Union[str, None] = "b6a470691313"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("organization_inbound_emails", sa.Column("fields_encrypted", sa.Boolean(), nullable=True))
    op.add_column("organization_inbound_emails", sa.Column("links_ciphertext", sa.Text(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("organization_inbound_emails", "links_ciphertext")
    op.drop_column("organization_inbound_emails", "fields_encrypted")
