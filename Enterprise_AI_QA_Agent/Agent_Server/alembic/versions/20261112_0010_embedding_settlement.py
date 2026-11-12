"""Add settlement-only embedding lineage without modifying original jobs.

Revision ID: 20261112_0010
Revises: 20261112_0009
"""
import re
from alembic import op

revision="20261112_0010"
down_revision="20261112_0009"
branch_labels=None
depends_on=None


def upgrade():
    database=op.get_context().config.attributes["settings"].database
    quote=op.get_bind().dialect.identifier_preparer.quote
    parts=[quoted.replace('""','"') if quoted else plain.strip().lower()
        for quoted,plain in re.findall(r'"((?:[^"]|"")*)"|([^".]+)',database.postgres_embedding_job_table)]
    table=".".join(quote(part) for part in parts)
    for column,kind in (("execution_kind","TEXT"),("settlement_admission","JSONB"),("settlement_receipt","JSONB")):
        op.execute(f"ALTER TABLE IF EXISTS {table} ADD COLUMN IF NOT EXISTS {column} {kind} NULL")


def downgrade():
    raise RuntimeError("Case embedding settlement evidence cannot be destructively downgraded.")
