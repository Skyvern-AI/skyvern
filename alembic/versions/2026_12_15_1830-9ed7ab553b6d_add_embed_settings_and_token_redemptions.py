"""add embed settings and token redemptions

Revision ID: 9ed7ab553b6d
Revises: 59e89db4eb65
Create Date: 2026-12-15T18:30:40.226299+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "9ed7ab553b6d"
down_revision: Union[str, None] = "59e89db4eb65"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "organization_embed_settings",
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("allowed_parent_origins", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("modified_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.organization_id"]),
        sa.PrimaryKeyConstraint("organization_id"),
    )
    op.create_table(
        "embed_token_redemptions",
        sa.Column("token_id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("expires_at", sa.DateTime(), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("token_id"),
    )
    op.create_index(
        op.f("ix_embed_token_redemptions_expires_at"), "embed_token_redemptions", ["expires_at"], unique=False
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_embed_token_redemptions_expires_at"), table_name="embed_token_redemptions")
    op.drop_table("embed_token_redemptions")
    op.drop_table("organization_embed_settings")
