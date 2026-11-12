"""Add vector application evidence while retaining original provider facts.

Revision ID: 20261112_0007
Revises: 20261112_0006
"""
import re

from alembic import op

revision = "20261112_0007"
down_revision = "20261112_0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    database = op.get_context().config.attributes["settings"].database
    quote = op.get_bind().dialect.identifier_preparer.quote
    parts = [quoted.replace('""', '"') if quoted else plain.strip().lower()
        for quoted, plain in re.findall(r'"((?:[^"]|"")*)"|([^".]+)', database.postgres_embedding_job_table)]
    table = ".".join(quote(part) for part in parts)
    op.execute(f"ALTER TABLE IF EXISTS {table} ADD COLUMN IF NOT EXISTS vector_application JSONB NULL")


def downgrade() -> None:
    raise RuntimeError("Case embedding application evidence cannot be destructively downgraded.")
