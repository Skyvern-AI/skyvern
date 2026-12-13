"""Index accepted Gmail sends by organization and Gmail message id.

Revision ID: 0260cc04f31d
Revises: b1f527289d48
Create Date: 2026-12-10T18:52:31.730808+00:00

"""

from typing import Sequence, Union

import sqlalchemy as sa

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0260cc04f31d"
down_revision: Union[str, None] = "b1f527289d48"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX_NAME = "ix_gmail_send_dispatches_accepted_message"
TABLE_NAME = "gmail_send_dispatches"


def upgrade() -> None:
    invalid_leftover = (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT c.oid::regclass::text FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
                f"WHERE c.relname = :name AND i.indrelid = '{TABLE_NAME}'::regclass AND NOT i.indisvalid"
            ),
            {"name": INDEX_NAME},
        )
        .scalar()
    )
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s';")
        op.execute("SET statement_timeout = '3h';")
        try:
            if invalid_leftover:
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {invalid_leftover};")
            op.create_index(
                INDEX_NAME,
                TABLE_NAME,
                ["organization_id", "provider_message_id"],
                postgresql_where=sa.text("status = 'accepted'"),
                postgresql_concurrently=True,
                if_not_exists=True,
            )
        finally:
            op.execute("RESET statement_timeout;")
            op.execute("RESET lock_timeout;")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s';")
        op.execute("SET statement_timeout = '3h';")
        try:
            op.drop_index(
                INDEX_NAME,
                table_name=TABLE_NAME,
                postgresql_concurrently=True,
                if_exists=True,
            )
        finally:
            op.execute("RESET statement_timeout;")
            op.execute("RESET lock_timeout;")
