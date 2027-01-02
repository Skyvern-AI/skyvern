"""Add the employee tables.

Revision ID: 6c084f2cb649
Revises: 4e938620d30d
Create Date: 2027-01-01T06:35:07.463642+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "6c084f2cb649"
down_revision: Union[str, None] = "4e938620d30d"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "employees",
        sa.Column("employee_id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("name", sa.String(), nullable=False),
        sa.Column("title", sa.String(), nullable=False),
        sa.Column("picture_key", sa.String(), nullable=True),
        sa.Column("picture", sa.LargeBinary(), nullable=True),
        sa.Column("picture_sha256", sa.String(), nullable=True),
        sa.Column("role_id", sa.String(), nullable=True),
        sa.Column("status", sa.String(), server_default="training", nullable=False),
        sa.Column("created_by", sa.String(), nullable=False),
        sa.Column("responsibilities", sa.JSON(), nullable=False),
        sa.Column("workflow_permanent_id", sa.String(), nullable=True),
        sa.Column("workflow_version", sa.Integer(), nullable=True),
        sa.Column("model", sa.String(), nullable=True),
        sa.Column("monthly_budget_credits", sa.Integer(), server_default="100000", nullable=False),
        sa.Column("reminder_minutes", sa.Integer(), server_default="15", nullable=False),
        sa.Column("cancel_minutes", sa.Integer(), server_default="1440", nullable=False),
        sa.Column("time_zone", sa.String(), nullable=False),
        sa.Column("signature_says_ai", sa.Boolean(), server_default=sa.true(), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("modified_at", sa.DateTime(), nullable=False),
        sa.Column("deleted_at", sa.DateTime(), nullable=True),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.organization_id"]),
        sa.PrimaryKeyConstraint("employee_id"),
        sa.UniqueConstraint("workflow_permanent_id", name="uq_employees_workflow_permanent_id"),
    )
    op.create_index("ix_employees_org_created_at", "employees", ["organization_id", "created_at"])
    op.create_table(
        "employee_cases",
        sa.Column("case_id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("employee_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("external_key", sa.String(), nullable=False),
        sa.Column("title", sa.UnicodeText(), nullable=True),
        sa.Column("state", sa.String(), server_default="open", nullable=False),
        sa.Column("waiting_for", sa.String(), nullable=True),
        sa.Column("wake_at", sa.DateTime(), nullable=True),
        sa.Column("approved_sender", sa.String(), nullable=True),
        sa.Column("notes", sa.UnicodeText(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("modified_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.organization_id"]),
        sa.ForeignKeyConstraint(["employee_id"], ["employees.employee_id"]),
        sa.PrimaryKeyConstraint("case_id"),
        sa.UniqueConstraint("employee_id", "external_key", name="uq_employee_cases_employee_external_key"),
    )
    op.create_index(
        "ix_employee_cases_org_employee_modified_at",
        "employee_cases",
        ["organization_id", "employee_id", "modified_at"],
    )
    op.create_index(
        "ix_employee_cases_waiting_wake_at",
        "employee_cases",
        ["wake_at"],
        postgresql_where=sa.text("state = 'waiting' AND wake_at IS NOT NULL"),
    )
    op.create_table(
        "employee_run_history",
        sa.Column("entry_id", sa.String(), nullable=False),
        sa.Column("organization_id", sa.String(), nullable=False),
        sa.Column("employee_id", sa.String(), nullable=False),
        sa.Column("case_id", sa.String(), nullable=False),
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("written_by", sa.String(), nullable=False),
        sa.Column("text", sa.UnicodeText(), nullable=True),
        sa.Column("data", sa.JSON(), nullable=True),
        sa.Column("status", sa.String(), nullable=True),
        sa.Column("asked_step", sa.JSON(), nullable=True),
        sa.Column("remind_at", sa.DateTime(), nullable=True),
        sa.Column("expires_at", sa.DateTime(), nullable=True),
        sa.Column("workflow_run_id", sa.String(), nullable=True),
        sa.Column("dedupe_key", sa.String(), nullable=True),
        sa.Column("read_by_run_id", sa.String(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("modified_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["organization_id"], ["organizations.organization_id"]),
        sa.ForeignKeyConstraint(["employee_id"], ["employees.employee_id"]),
        sa.ForeignKeyConstraint(["case_id"], ["employee_cases.case_id"]),
        sa.PrimaryKeyConstraint("entry_id"),
    )
    op.create_index(
        "ux_employee_run_history_employee_dedupe_key",
        "employee_run_history",
        ["employee_id", "dedupe_key"],
        unique=True,
        postgresql_where=sa.text("dedupe_key IS NOT NULL"),
    )
    op.create_index("ix_employee_run_history_case_created_at", "employee_run_history", ["case_id", "created_at"])
    op.create_index(
        "ix_employee_run_history_org_employee_created_at",
        "employee_run_history",
        ["organization_id", "employee_id", "created_at"],
    )
    op.create_index(
        "ix_employee_run_history_open",
        "employee_run_history",
        ["organization_id", "employee_id"],
        postgresql_where=sa.text("status = 'open'"),
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_table("employee_run_history")
    op.drop_table("employee_cases")
    op.drop_table("employees")
