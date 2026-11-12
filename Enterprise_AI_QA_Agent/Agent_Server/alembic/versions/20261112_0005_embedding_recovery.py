"""Preserve the interrupted embedding job phase without rewriting old outcomes.

Revision ID: 20261112_0005
Revises: 20261019_0004
Fresh stores retain their initializer; existing and absent stores are both valid.
"""
import re

from alembic import op

revision = "20261112_0005"
down_revision = "20261019_0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Frozen quoting convention from 0004; no import of a mutable runtime writer.
    database = op.get_context().config.attributes["settings"].database
    quote = op.get_bind().dialect.identifier_preparer.quote
    parts = [quoted.replace('""', '"') if quoted else plain.strip().lower()
        for quoted, plain in re.findall(r'"((?:[^"]|"")*)"|([^".]+)', database.postgres_embedding_job_table)]
    table = ".".join(quote(part) for part in parts)
    op.execute(f"ALTER TABLE IF EXISTS {table} ADD COLUMN IF NOT EXISTS recovery_phase TEXT NULL")
    op.execute(f"ALTER TABLE IF EXISTS {table} ADD COLUMN IF NOT EXISTS execution_protocol_version INTEGER NULL")


def downgrade() -> None:
    raise RuntimeError("Embedding recovery phase evidence cannot be destructively downgraded.")
