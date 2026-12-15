"""add embed browsing restrictions

Revision ID: 5163bc4dabd3
Revises: 9ed7ab553b6d
Create Date: 2026-12-15T19:26:51.303126+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "5163bc4dabd3"
down_revision: Union[str, None] = "9ed7ab553b6d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "organization_embed_settings",
        sa.Column("allowed_browsing_hosts", sa.JSON(), server_default=sa.text("'[]'"), nullable=False),
    )
    op.add_column(
        "organization_embed_settings",
        sa.Column("allow_file_uploads", sa.Boolean(), server_default=sa.true(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("organization_embed_settings", "allow_file_uploads")
    op.drop_column("organization_embed_settings", "allowed_browsing_hosts")
