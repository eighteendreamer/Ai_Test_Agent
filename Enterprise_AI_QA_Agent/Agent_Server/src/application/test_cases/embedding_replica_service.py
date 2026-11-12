"""Publish or repair the same applied case vector through the existing Redis CAS."""
import asyncio
import logging

from src.schemas.case_embedding_replica import CaseEmbeddingReplicaResult

LOGGER = logging.getLogger(__name__)


class CaseEmbeddingReplicaService:
    def __init__(self, store, redis):
        self._store, self._redis = store, redis

    async def publish(self, execution):
        return await self._publish(execution.claim.task_id, lambda: self._store.load_applied_replica_source(execution), execution)

    async def repair(self, task_id):
        return await self._publish(task_id, lambda: self._store.load_saved_replica_source(task_id))

    async def _publish(self, task_id, load_source, execution=None):
        try:
            source = await load_source()
            target = self._redis.case_replica_target(source)
            receipt = await self._store.record_replica_observation(source, target, verified=False, execution=execution)
            request = dict(entity="test_case", embedding_version=source.embedding_version, point_id=source.point_id,
                vector=list(source.vector), metadata=dict(source.metadata), source_updated_at=source.source_updated_at)
            current = await self._redis.matches_replica(**request)
            if not current:
                await self._redis.create_index(entity="test_case", embedding_version=source.embedding_version, dimension=len(source.vector))
                await self._redis.upsert(**request)
                if not await self._redis.matches_replica(**request):
                    raise RuntimeError("Case vector replica does not match its original applied source")
            if await load_source() != source:
                raise RuntimeError("Case vector replica source changed during publication")
            if self._redis.case_replica_target(source) != target:
                raise RuntimeError("Case vector replica target changed during publication")
            await self._store.record_replica_observation(source, target, verified=True, execution=execution)
            key = self._redis.prefix("test_case", source.embedding_version) + source.point_id
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("case_embedding_replica_unconfirmed", extra={"task_id": task_id,
                "error_type": type(exc).__name__, "automatic_replay": False})
            raise
        LOGGER.info("case_embedding_replica_verified", extra={"task_id": task_id, "operation_id": source.operation_id,
            "inserted_count": int(not current), "automatic_replay": False})
        return CaseEmbeddingReplicaResult(task_id, source.operation_id, source.source_updated_at, key, not current,
            receipt.replica_operation_id)
