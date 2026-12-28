"""Add reached workflow login Credential associations.

Revision ID: 59e89db4eb65
Revises: 0260cc04f31d
Create Date: 2026-12-11T09:22:49.772253+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "59e89db4eb65"
down_revision: Union[str, None] = "0260cc04f31d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "workflow_run_login_credentials",
        sa.Column("workflow_run_id", sa.String(), sa.ForeignKey("workflow_runs.workflow_run_id", ondelete="CASCADE")),
        sa.Column("organization_id", sa.String()),
        sa.Column("credential_id", sa.String()),
        sa.PrimaryKeyConstraint("workflow_run_id", "organization_id", "credential_id"),
    )
    op.create_index(
        "ix_wr_login_credentials_lookup",
        "workflow_run_login_credentials",
        ["organization_id", "credential_id", "workflow_run_id"],
    )


def downgrade() -> None:
    if op.get_context().dialect.name == "postgresql":
        op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("workflow_run_login_credentials")
