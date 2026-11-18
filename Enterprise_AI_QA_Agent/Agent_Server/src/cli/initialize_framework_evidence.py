"""Inspect or explicitly initialize existing stores' backup evidence tables."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys

from src.core.config import get_settings
from src.core.log_format import configure_logging
from src.infrastructure.postgres_identifiers import derived_postgres_table, postgres_relation_sql
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore


LOGGER = logging.getLogger(__name__)


def _evidence_tables(settings, scope):
    tables = {}
    if scope in {"memory", "all"}:
        memory = settings.database.postgres_memory_table
        tables.update({label: derived_postgres_table(memory, suffix) for label, suffix in (
            ("memory_embedding_operations", "emb_ops"), ("memory_vector_replicas", "vec_replicas"),
            ("memory_vector_queries", "vec_queries"), ("memory_vector_repairs", "vec_repairs"))})
    if scope in {"resource-cleanup", "all"}:
        cleanup = postgres_relation_sql((settings.database.postgres_resource_cleanup_table,))
        tables.update(resource_cleanup=cleanup, resource_cleanup_query=derived_postgres_table(cleanup, "query"))
    return tables


def _presence(settings, tables):
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        result = {}
        for label, table in tables.items():
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            result[label] = cur.fetchone()["relation"] is not None
        return result


async def execute(args):
    if not args.postgres_database.strip():
        raise ValueError("Explicit existing PostgreSQL database is required")
    settings = get_settings().model_copy(deep=True)
    settings.database.postgres_database = args.postgres_database
    tables = _evidence_tables(settings, args.scope)
    before = await asyncio.to_thread(_presence, settings, tables)
    if args.execute:
        # Reuse store-owned DDL. Never initialize a Worker, reaper, provider,
        # Redis client or the Memory source as a side effect of maintenance.
        actions = []
        if args.scope in {"memory", "all"}:
            actions.append(("memory", PostgresVectorMemoryStore(settings).initialize_evidence))
        if args.scope in {"resource-cleanup", "all"}:
            actions.append(("resource-cleanup", PostgresResourceCleanupStore(settings).initialize))
        for phase, initialize in actions:
            LOGGER.info("framework_evidence_initialization_started",
                extra={"monitor_operation": "initialize_framework_evidence", "recovery_phase": phase, "status": "started"})
            try:
                await initialize()
            except Exception as exc:
                # Each store owns its transaction; report the failing phase
                # without promising an atomic migration across both stores.
                LOGGER.error("framework_evidence_initialization_failed", extra={
                    "monitor_operation": "initialize_framework_evidence", "recovery_phase": phase,
                    "status": "failed", "error_type": type(exc).__name__})
                raise
            LOGGER.info("framework_evidence_initialization_completed",
                extra={"monitor_operation": "initialize_framework_evidence", "recovery_phase": phase, "status": "initialized"})
    after = await asyncio.to_thread(_presence, settings, tables)
    if args.execute and not all(after.values()):
        raise RuntimeError("Evidence table initialization did not persist all selected relations")
    return {"execute": args.execute, "scope": args.scope,
        "status": "initialized" if args.execute else "inspected", "before": before, "after": after}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--postgres-database", required=True, help="Explicit existing maintenance database")
    parser.add_argument("--scope", required=True, choices=("memory", "resource-cleanup", "all"))
    parser.add_argument("--execute", action="store_true",
        help="Initialize only the selected evidence tables; default is a read-only presence check")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args)), sort_keys=True))
    except Exception as exc:
        # Driver messages can contain credentials or private record material.
        print(f"framework_evidence_initialization_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
