"""Add native creation lifecycle facts without rewriting old allocations.

Revision ID: 20261113_0011
Revises: 20261112_0010
"""
from alembic import op
import re

revision="20261113_0011"
down_revision="20261112_0010"
branch_labels=None
depends_on=None


def upgrade():
    name=op.get_context().config.attributes["settings"].database.postgres_browser_allocation_table
    quote=op.get_bind().dialect.identifier_preparer.quote
    parts=[quoted.replace('""','"') if quoted else plain.strip().lower()
        for quoted,plain in re.findall(r'"((?:[^"]|"")*)"|([^".]+)',name)]
    table=".".join(quote(part) for part in parts)
    op.execute(f"ALTER TABLE IF EXISTS {table} ADD COLUMN IF NOT EXISTS process_scope JSONB NULL")


def downgrade():
    raise RuntimeError("Browser process scope evidence cannot be destructively downgraded.")
