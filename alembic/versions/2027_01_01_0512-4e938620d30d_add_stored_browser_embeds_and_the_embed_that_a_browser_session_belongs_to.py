"""Add stored browser embeds, and the embed that a browser session belongs to.

Revision ID: 4e938620d30d
Revises: b67bc2e65b3a
Create Date: 2027-01-01T05:12:27.868535+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "4e938620d30d"
down_revision: Union[str, None] = "b67bc2e65b3a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "browser_embeds",
        sa.Column("browser_embed_id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("parent_origin", sa.String(), nullable=False),
        sa.Column("allowed_browsing_hosts", sa.JSON(), nullable=False),
        sa.Column("allow_file_uploads", sa.Boolean(), nullable=False),
        sa.Column("max_open_browsers", sa.Integer(), nullable=False),
        sa.Column("browser_minutes", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("turned_off_by", sa.String(), nullable=True),
        sa.Column("turned_off_at", sa.DateTime(), nullable=True),
        sa.PrimaryKeyConstraint("browser_embed_id"),
    )
    op.create_index(op.f("ix_browser_embeds_organization_id"), "browser_embeds", ["organization_id"])
    op.add_column("persistent_browser_sessions", sa.Column("browser_embed_id", sa.String(), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("persistent_browser_sessions", "browser_embed_id")
    op.drop_index(op.f("ix_browser_embeds_organization_id"), table_name="browser_embeds")
    op.drop_table("browser_embeds")
