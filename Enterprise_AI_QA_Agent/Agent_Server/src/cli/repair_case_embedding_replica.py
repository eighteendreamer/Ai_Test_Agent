"""Preview or repair one case replica with durable evidence, without provider or job replay."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import asdict

from src.application.test_cases.embedding_replica_service import CaseEmbeddingReplicaService
from src.core.config import get_settings
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore
from src.infrastructure.redis_vector_store import RedisVectorStore


async def _run(args):
    settings = get_settings()
    store = PostgresTestCaseEmbeddingStore(settings)
    replica = None
    if args.execute:
        redis = RedisVectorStore(settings.database.redis_url,
            socket_timeout_seconds=settings.orchestration.redis_vector_socket_timeout_seconds)
        try:
            await redis.connect()
            result = await CaseEmbeddingReplicaService(store, redis).repair(args.task_id)
            replica = {**asdict(result), "status": "verified",
                "source_updated_at": result.source_updated_at.isoformat(timespec="microseconds")}
        finally:
            await redis.close()
    report = await store.reconcile_application(args.task_id)
    return {"execute": args.execute, "replica": replica, "observation": report.model_dump(mode="json")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id", required=True, help="Exact existing job identity")
    parser.add_argument("--execute", action="store_true", help="Repair Redis and record replica evidence; default is read-only PostgreSQL preview")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(_run(args)), ensure_ascii=False))
    except Exception as exc:
        print(f"case_embedding_replica_repair_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
