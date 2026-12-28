"""index paused workflow run groups and add run group progress subscriptions

Revision ID: e3ad3805a4bb
Revises: 1d6de63be192
Create Date: 2026-12-02T19:09:50.323270+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "e3ad3805a4bb"
down_revision: Union[str, None] = "1d6de63be192"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_INDEX_NAME = "idx_workflow_run_groups_paused_modified_at"


def upgrade() -> None:
    with op.get_context().autocommit_block():
        invalid = (
            op.get_bind()
            .execute(
                sa.text(
                    "SELECT 1 FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
                    "WHERE c.relname = :name AND NOT i.indisvalid"
                ),
                {"name": _INDEX_NAME},
            )
            .scalar()
        )
        if invalid:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX_NAME}")
        op.create_index(
            _INDEX_NAME,
            "workflow_run_groups",
            ["modified_at"],
            postgresql_where=sa.text("status = 'paused'"),
            postgresql_concurrently=True,
            if_not_exists=True,
        )
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "workflow_run_group_progress_subscriptions",
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("consumer_key", sa.String(), nullable=False),
        sa.Column("workflow_run_group_id", sa.String(), nullable=False),
        sa.Column("arm_id", sa.String(), nullable=False),
        sa.Column("initiated_by_user_id", sa.String(), nullable=True),
        sa.Column("initiated_by_api_key_id", sa.String(), nullable=True),
        sa.Column("target_final_count", sa.Integer(), nullable=True),
        sa.Column("claim_token", sa.String(), nullable=True),
        sa.Column("claim_expires_at", sa.DateTime(), nullable=True),
        sa.Column("failure_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("modified_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(
            ["workflow_run_group_id"], ["workflow_run_groups.workflow_run_group_id"], ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("organization_id", "consumer_key", "workflow_run_group_id"),
    )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(_INDEX_NAME, table_name="workflow_run_groups", postgresql_concurrently=True, if_exists=True)
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("workflow_run_group_progress_subscriptions")
