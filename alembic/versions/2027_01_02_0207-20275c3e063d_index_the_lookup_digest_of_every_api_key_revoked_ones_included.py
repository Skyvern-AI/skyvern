"""index the lookup digest of every API key, revoked ones included

Revision ID: 20275c3e063d
Revises: 6c084f2cb649
Create Date: 2027-01-02T02:07:18.839454+00:00

"""

from typing import Sequence, Union

from sqlalchemy import text

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20275c3e063d"
down_revision: Union[str, None] = "6c084f2cb649"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE_NAME = "organization_auth_tokens"
INDEX_NAME = "ix_organization_auth_tokens_key_lookup_digest"
INDEX_STATE_SQL = (
    "SELECT i.indisvalid FROM pg_class c JOIN pg_index i ON i.indexrelid = c.oid "
    f"WHERE c.relname = :name AND i.indrelid = '{TABLE_NAME}'::regclass"
)


def upgrade() -> None:
    is_valid = op.get_bind().execute(text(INDEX_STATE_SQL), {"name": INDEX_NAME}).scalar()
    if is_valid:
        return
    with op.get_context().autocommit_block():
        op.execute("SET statement_timeout = '1h'")
        try:
            op.execute("SET lock_timeout = '5s'")
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME}")
            op.execute("SET lock_timeout = 0")
            op.execute(
                f"CREATE INDEX CONCURRENTLY {INDEX_NAME} ON {TABLE_NAME} (key_lookup_digest) "
                "WHERE key_lookup_digest IS NOT NULL"
            )
        finally:
            op.execute("RESET statement_timeout")
            op.execute("RESET lock_timeout")


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute("SET lock_timeout = '5s'")
        try:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {INDEX_NAME}")
        finally:
            op.execute("RESET lock_timeout")
