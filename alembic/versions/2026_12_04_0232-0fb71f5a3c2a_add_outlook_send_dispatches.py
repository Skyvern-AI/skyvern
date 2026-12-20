"""add outlook_send_dispatches

Revision ID: 0fb71f5a3c2a
Revises: e3ad3805a4bb
Create Date: 2026-12-04T02:32:00.003477+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0fb71f5a3c2a"
down_revision: Union[str, None] = "e3ad3805a4bb"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "outlook_send_dispatches",
        sa.Column("outlook_send_dispatch_id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("workflow_run_id", sa.String(), nullable=False),
        sa.Column("execution_key", sa.String(), nullable=False),
        sa.Column("block_label", sa.String(), nullable=False),
        sa.Column("credential_id", sa.String(), nullable=False),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("error_code", sa.String(), nullable=True),
        sa.Column("provider_status", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("modified_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('dispatching', 'accepted', 'failed', 'unknown')",
            name="ck_outlook_send_dispatches_status",
        ),
        sa.PrimaryKeyConstraint("outlook_send_dispatch_id"),
        sa.UniqueConstraint("workflow_run_id", "execution_key", name="uq_outlook_send_dispatches_execution"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("outlook_send_dispatches")
