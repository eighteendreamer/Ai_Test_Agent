"""Serialize first-use Memory evidence DDL with the existing short lock rule."""
from src.schemas.framework_approval import approval_value_hash


def evidence_table_exists(cur, table):
    cur.execute("SELECT to_regclass(%s) AS relation", (table,))
    return cur.fetchone()["relation"] is not None


def initialize_memory_evidence(cur, *, memory, table, resource, definition):
    if evidence_table_exists(cur, table):
        return
    cur.execute("SELECT %s::regclass::oid AS table_oid", (memory,))
    digest = approval_value_hash({"resource": resource, "table_oid": int(cur.fetchone()["table_oid"])})
    key = int(digest[:16], 16)
    if key >= 1 << 63:
        key -= 1 << 64
    cur.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s::bigint)", (key,))
    if not evidence_table_exists(cur, table):
        cur.execute(f"CREATE TABLE IF NOT EXISTS {table} ({definition})")
