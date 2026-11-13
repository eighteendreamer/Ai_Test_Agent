"""Minimal process ports for the original real case-replica confirmation test."""
from __future__ import annotations

import asyncio
import threading


def isolated_redis(url, prefix):
    from src.infrastructure.redis_vector_store import RedisVectorStore

    class IsolatedRedis(RedisVectorStore):
        def index_name(self, entity, version):
            return f"{prefix}index:{entity}:{version}"

        def prefix(self, entity, version):
            return f"{prefix}doc:{entity}:{version}:"

    return IsolatedRedis(url)


def confirmed_replica_producer(settings_data, task_id, prefix, entered, trace):
    # spawn imports this module before entry; no fixture collection may precede
    # the first trace. Production ports load inside the observable boundary.
    trace.put("producer_started")
    from src.core.config import Settings
    from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore as VectorStore
    from src.application.test_cases.embedding_replica_service import CaseEmbeddingReplicaService

    trace.put("replica_ports_loaded")

    async def run():
        settings = Settings.model_validate(settings_data)
        store, redis = VectorStore(settings), isolated_redis(settings.database.redis_url, prefix)
        save = store._record_replica_observation

        def committed(source, target, verified, execution):
            trace.put("confirmation_started" if verified else "intent_started")
            result = save(source, target, verified, execution)
            trace.put("confirmation_committed" if verified else "intent_committed")
            if verified:
                entered.set()
                threading.Event().wait()
            return result

        store._record_replica_observation = committed
        try:
            await redis.connect()
            trace.put("redis_connected")
            await CaseEmbeddingReplicaService(store, redis).repair(task_id)
        finally:
            await redis.close()

    asyncio.run(run())
