"""Inspect a Memory replica receipt/source, optionally reading its exact Redis target."""
from __future__ import annotations

import argparse
import asyncio
import sys

from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore


async def inspect(settings, operation_id, *, check_target):
    store = PostgresVectorMemoryStore(settings)
    if not check_target:
        return await store.reconcile_vector_replica(operation_id)
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics
    from src.infrastructure.redis_vector_store import RedisVectorStore

    vector = RedisVectorStore(settings.database.redis_url)
    try:
        return await MemoryVectorReplicaDiagnostics(store, vector).inspect(operation_id)
    finally:
        await vector.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True,
        help="Exact replica operation identity; no retry or repair is authorized")
    parser.add_argument("--check-target", action="store_true",
        help="Read only the exact recorded Redis target after source/connection identity checks")
    args = parser.parse_args()
    try:
        report = asyncio.run(inspect(get_settings(), args.operation_id, check_target=args.check_target))
        print(report.model_dump_json())
    except Exception as exc:
        # Driver/validation errors can carry private source or target material.
        print(f"memory_vector_replica_reconciliation_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
