"""Inspect or explicitly repair a Memory replica by its original operation identity."""
from __future__ import annotations

import argparse
import asyncio
import sys

from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore


async def inspect(settings, operation_id, *, check_target, execute=False):
    store = PostgresVectorMemoryStore(settings)
    if not check_target and not execute:
        return await store.reconcile_vector_replica(operation_id)
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics
    from src.infrastructure.redis_vector_store import RedisVectorStore

    vector = RedisVectorStore(settings.database.redis_url,
        socket_timeout_seconds=settings.orchestration.redis_vector_socket_timeout_seconds)
    try:
        if execute:
            from src.application.context.memory_runtime_service import MemoryRuntimeService

            return await MemoryRuntimeService(store, vector_store=vector).repair_vector_replica(operation_id)
        return await MemoryVectorReplicaDiagnostics(store, vector).inspect(operation_id)
    finally:
        await vector.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True,
        help="Exact existing replica operation identity")
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--check-target", action="store_true",
        help="Read only the exact recorded Redis target after source/connection identity checks")
    action.add_argument("--execute", action="store_true",
        help="Repair only the original source/Redis target; never replay a provider or graph")
    args = parser.parse_args()
    try:
        report = asyncio.run(inspect(get_settings(), args.operation_id,
            check_target=args.check_target, execute=args.execute))
        print(report.model_dump_json())
    except Exception as exc:
        # Driver/validation errors can carry private source or target material.
        print(f"memory_vector_replica_reconciliation_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
