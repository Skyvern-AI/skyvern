"""add API key lifecycle columns

Revision ID: 1d6de63be192
Revises: 4cc9d63a52bd
Create Date: 2026-12-02T08:10:30.100309+00:00

"""

from typing import Sequence, Union

from sqlalchemy import text

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "1d6de63be192"
down_revision: Union[str, None] = "4cc9d63a52bd"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "organization_auth_tokens"
INDEX_NAME = "uq_organization_auth_tokens_key_lookup_digest"
INDEX_DDL = (
    f"CREATE UNIQUE INDEX CONCURRENTLY {INDEX_NAME} ON {TABLE_NAME} (key_lookup_digest) "
    "WHERE valid AND key_lookup_digest IS NOT NULL"
)
INDEX_DEFINITION = "USING btree (key_lookup_digest) WHERE (valid AND (key_lookup_digest IS NOT NULL))"
INDEX_STATE_SQL = (
    "SELECT i.indisvalid, pg_get_indexdef(c.oid) FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
    f"WHERE c.relname = :name AND i.indrelid = '{TABLE_NAME}'::regclass"
)
STATEMENT_TIMEOUT = "3h"
LEFTOVER_DROP_LOCK_TIMEOUT = "5s"


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS expires_at TIMESTAMP WITHOUT TIME ZONE")
    op.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS last_used_at TIMESTAMP WITHOUT TIME ZONE")
    op.execute(f"ALTER TABLE {TABLE_NAME} ADD COLUMN IF NOT EXISTS key_lookup_digest VARCHAR")

    is_valid, definition = op.get_bind().execute(text(INDEX_STATE_SQL), {"name": INDEX_NAME}).first() or (None, "")
    if is_valid:
        if not (
            definition.startswith(f"CREATE UNIQUE INDEX {INDEX_NAME} ON ") and definition.endswith(INDEX_DEFINITION)
        ):
            raise RuntimeError(f"{INDEX_NAME} is valid but has the unexpected definition {definition!r}")
        return

    with op.get_context().autocommit_block():
        op.execute(f"SET statement_timeout = '{STATEMENT_TIMEOUT}'")
        try:
            if is_valid is False:
                op.execute(f"SET lock_timeout = '{LEFTOVER_DROP_LOCK_TIMEOUT}'")
                op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME}")
            op.execute("SET lock_timeout = 0")
            op.execute(INDEX_DDL)
        finally:
            op.execute("RESET statement_timeout")
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(f"SET lock_timeout = '{LEFTOVER_DROP_LOCK_TIMEOUT}'")
        op.execute(f"SET statement_timeout = '{STATEMENT_TIMEOUT}'")
        try:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME}")
        finally:
            op.execute("RESET statement_timeout")
            op.execute("RESET lock_timeout")

    op.execute(f"ALTER TABLE {TABLE_NAME} DROP COLUMN IF EXISTS key_lookup_digest")
    op.execute(f"ALTER TABLE {TABLE_NAME} DROP COLUMN IF EXISTS last_used_at")
    op.execute(f"ALTER TABLE {TABLE_NAME} DROP COLUMN IF EXISTS expires_at")
