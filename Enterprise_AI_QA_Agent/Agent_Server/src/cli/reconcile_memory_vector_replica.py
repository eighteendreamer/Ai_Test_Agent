"""Inspect or explicitly repair a Memory replica by its original operation identity."""
from __future__ import annotations

import argparse
import asyncio
import sys

from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore


async def inspect(settings, operation_id, *, check_target, execute=False, record_query=None, read_query=None,
    record_repair=None, read_repair=None):
    store = PostgresVectorMemoryStore(settings)
    if read_repair is not None:
        from src.schemas.memory_vector_replica import MemoryVectorReplicaRepairLookup

        return MemoryVectorReplicaRepairLookup(replica_operation_id=operation_id, repair_id=read_repair,
            repair=await store.get_vector_replica_repair(operation_id, read_repair))
    if read_query is not None:
        from src.schemas.memory_vector_replica import MemoryVectorReplicaTargetQueryLookup

        return MemoryVectorReplicaTargetQueryLookup(replica_operation_id=operation_id, query_id=read_query,
            query=await store.get_vector_replica_target_query(operation_id, read_query))
    if not check_target and not execute and record_query is None and record_repair is None:
        return await store.reconcile_vector_replica(operation_id)
    if record_repair is not None:
        existing = await store.get_vector_replica_repair(operation_id, record_repair)
        if existing is not None:
            return existing
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics
    from src.infrastructure.redis_vector_store import RedisVectorStore

    vector = RedisVectorStore(settings.database.redis_url,
        socket_timeout_seconds=settings.orchestration.redis_vector_socket_timeout_seconds)
    try:
        if execute:
            from src.application.context.memory_runtime_service import MemoryRuntimeService

            return await MemoryRuntimeService(store, vector_store=vector).repair_vector_replica(operation_id)
        if record_repair is not None:
            from src.application.context.memory_runtime_service import MemoryRuntimeService

            return await MemoryRuntimeService(store, vector_store=vector).repair_vector_replica(
                operation_id, repair_id=record_repair)
        if record_query is not None:
            return await MemoryVectorReplicaDiagnostics(store, vector).record_query(operation_id, record_query)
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
    action.add_argument("--record-target-query", metavar="QUERY_ID",
        help="Persist one exact target query; an existing ID only returns its original history")
    action.add_argument("--read-target-query", metavar="QUERY_ID",
        help="Read persisted query history from PostgreSQL only, without initializing missing stores")
    action.add_argument("--record-repair", metavar="REPAIR_ID",
        help="Record one repair attempt; an existing ID returns history without replaying Redis writes")
    action.add_argument("--read-repair", metavar="REPAIR_ID",
        help="Read persisted repair history from PostgreSQL only, without initializing missing stores")
    args = parser.parse_args()
    try:
        report = asyncio.run(inspect(get_settings(), args.operation_id,
            check_target=args.check_target, execute=args.execute,
            record_query=args.record_target_query, read_query=args.read_target_query,
            record_repair=args.record_repair, read_repair=args.read_repair))
        print(report.model_dump_json())
    except Exception as exc:
        # Driver/validation errors can carry private source or target material.
        print(f"memory_vector_replica_reconciliation_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
