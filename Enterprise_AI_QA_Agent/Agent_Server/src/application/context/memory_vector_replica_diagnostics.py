"""Observe the exact recorded Redis target without publishing or settling it."""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone

from redis.exceptions import RedisError

from src.schemas.memory_vector_replica import MemoryVectorReplicaTargetObservation, memory_vector_replica_metadata

LOGGER = logging.getLogger(__name__)


class MemoryVectorReplicaDiagnostics:
    def __init__(self, memory_store, vector_store):
        self._memory, self._vector = memory_store, vector_store

    async def inspect(self, operation_id):
        try:
            report = await self._inspect(operation_id)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_vector_replica_target_observation_rejected", extra={
                "operation_id": operation_id, "error_type": type(exc).__name__, "automatic_replay": False,
            })
            raise
        LOGGER.info("memory_vector_replica_target_observed", extra={
            "operation_id": operation_id, "status": report.target_status,
            "reason_code": report.reason_code, "automatic_replay": False,
        })
        return report

    async def record_query(self, operation_id, query_id):
        try:
            existing = await self._memory.get_vector_replica_target_query(operation_id, query_id)
            if existing is not None:
                LOGGER.info("memory_vector_replica_target_query_reused", extra={
                    "operation_id": operation_id, "query_id": query_id, "status": existing.status,
                    "automatic_replay": False,
                })
                return existing
            snapshot = await self._memory.load_vector_replica_diagnostic(operation_id)
            pending, may_read = await self._memory.begin_vector_replica_target_query(snapshot, query_id)
            LOGGER.info("memory_vector_replica_target_query_requested", extra={
                "operation_id": operation_id, "query_id": query_id, "may_read": may_read, "automatic_replay": False,
            })
            if not may_read:
                return pending
            observation = await self._inspect(operation_id, snapshot=snapshot)
            recorded = await self._memory.record_vector_replica_target_query(pending, observation)
        except (Exception, asyncio.CancelledError) as exc:
            LOGGER.warning("memory_vector_replica_target_query_failed", extra={
                "operation_id": operation_id, "query_id": query_id, "error_type": type(exc).__name__,
                "automatic_replay": False,
            })
            raise
        LOGGER.info("memory_vector_replica_target_query_recorded", extra={
            "operation_id": operation_id, "query_id": query_id, "status": observation.target_status,
            "automatic_replay": False,
        })
        return recorded

    async def _inspect(self, operation_id, *, snapshot=None):
        if snapshot is None:
            snapshot = await self._memory.load_vector_replica_diagnostic(operation_id)
        observation, receipt, source = snapshot.observation, snapshot.receipt, snapshot.source
        if (receipt is None or source is None
            or observation.reason_code not in {"intent_unconfirmed", "receipt_source_verified"}):
            return MemoryVectorReplicaTargetObservation(source=observation,
                target_status="not_checked", reason_code="source_not_verified")
        target = self._vector.memory_replica_target(source)
        if target != receipt.target:
            return MemoryVectorReplicaTargetObservation(source=observation,
                target_status="identity_mismatch", reason_code="target_identity_mismatch")
        try:
            matching = await self._vector.matches_replica(entity="memory", embedding_version=receipt.embedding_version,
                point_id=source.id, vector=list(source.embedding), metadata=memory_vector_replica_metadata(source),
                source_updated_at=source.updated_at)
        except RedisError as exc:
            LOGGER.warning("memory_vector_replica_target_read_failed", extra={
                "operation_id": operation_id, "error_type": type(exc).__name__, "status": "unknown",
            })
            return MemoryVectorReplicaTargetObservation(source=observation,
                target_status="unavailable", reason_code="target_read_failed", error_type=type(exc).__name__)
        except ValueError as exc:
            LOGGER.warning("memory_vector_replica_target_contract_mismatch", extra={
                "operation_id": operation_id, "error_type": type(exc).__name__, "status": "unknown",
            })
            return MemoryVectorReplicaTargetObservation(source=observation,
                target_status="incompatible", reason_code="target_contract_mismatch", error_type=type(exc).__name__)
        observed_at = datetime.now(timezone.utc)
        after = await self._memory.load_vector_replica_diagnostic(operation_id)
        values = dict(source=observation, source_recheck=after.observation,
            target_checked=True, target_observed_at=observed_at)
        if after.receipt != receipt or after.source != source:
            return MemoryVectorReplicaTargetObservation(**values,
                target_status="unknown", reason_code="source_or_receipt_changed")
        if self._vector.memory_replica_target(source) != target:
            return MemoryVectorReplicaTargetObservation(**values,
                target_status="identity_mismatch", reason_code="target_identity_changed")
        return MemoryVectorReplicaTargetObservation(**values,
            target_status="matching" if matching else "not_matching",
            reason_code="target_matches" if matching else "target_not_matching")
