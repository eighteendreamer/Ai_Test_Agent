"""Reaps expired resource leases and invokes type-specific external cleanup."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from src.infrastructure.redis_task_queue import QueuedTask
from src.core.request_context import bind_request_context, get_request_context
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from redis.exceptions import RedisError
from src.runtime.resource_lease_manager import (
    ExpiredResourceLease,
    RedisResourceLeaseManager,
)
from src.runtime.task_deferred import TaskDeferred

LOGGER = logging.getLogger(__name__)
CleanupCallback = Callable[[ExpiredResourceLease], Awaitable[None]]


class ResourceCleanupWorker:
    def __init__(
        self,
        manager: RedisResourceLeaseManager,
        *,
        interval_seconds: float = 30.0,
        reconcilers=(),
        worker_id: str = "",
    ) -> None:
        if interval_seconds <= 0:
            raise ValueError("Resource cleanup interval must be positive")
        self._manager = manager
        self._interval_seconds = interval_seconds
        self._stop = asyncio.Event()
        self._reconcilers = tuple(reconcilers)
        self._worker_id = worker_id

    def stop(self) -> None:
        self._stop.set()

    async def run_once(self, *, limit: int = 100) -> int:
        # The reaper runs outside any request or delivery, so it pins its own identity.
        with bind_request_context(worker_id=self._worker_id, task_type="resource_cleanup"):
            expired = await self._manager.reap_expired(limit=limit)
            await self._manager.reconcile_quota_usage()
            results = await asyncio.gather(
                *(reconciler.reconcile(self._manager) for reconciler in self._reconcilers),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, BaseException):
                    raise result
            for lease in expired:
                LOGGER.info("resource_cleanup_task_enqueued", extra={
                    "resource_type": lease.resource_type,
                    "resource_id": lease.resource_id,
                    "external_resource_id": lease.external_resource_id,
                    "run_id": lease.run_id,
                    "run_item_id": lease.run_item_id,
                    "attempt_id": lease.attempt_id,
                })
            return len(expired)

    async def run(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_once()
            except RedisError as exc:
                LOGGER.warning("resource_cleanup_redis_unavailable", extra={
                    "error_type": type(exc).__name__,
                })
            except Exception as exc:
                LOGGER.exception("resource_cleanup_inventory_failed", extra={"error_type": type(exc).__name__})
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval_seconds)
            except asyncio.TimeoutError:
                pass


class ResourceCleanupTaskHandler:
    """One receipt protocol for an explicit close and its Stream recovery."""

    def __init__(self, store: PostgresResourceCleanupStore,
                 callbacks: dict[str, CleanupCallback] | None = None,
                 *, manager: RedisResourceLeaseManager) -> None:
        self._store = store
        self._callbacks = callbacks or {}
        self._manager = manager

    async def __call__(self, task: QueuedTask) -> None:
        payload = task.payload
        task_type = str(payload.get("task_type") or "")
        if task_type != "cleanup_task":
            raise ValueError(
                f"Cleanup stream message {task.message_id} has task_type={task_type!r}"
            )
        lease = ExpiredResourceLease.from_payload(payload)
        delivery_task_id = str(payload.get("task_id") or f"task_cleanup_{lease.lease_token}")
        await self.execute(lease,task_id=delivery_task_id,orphan_inventory=payload.get("cleanup_reason")=="orphan_inventory")

    async def execute(self,lease: ExpiredResourceLease,*,task_id: str,orphan_inventory: bool=False) -> None:
        """Use the original operation identity without fabricating a delivery."""
        if not isinstance(task_id,str) or not task_id.strip():
            raise ValueError("Cleanup requires its original task identity")
        delivery_task_id=task_id
        context = get_request_context()
        worker_id = str(context.worker_id if context and context.worker_id else "cleanup")
        decision = await self._store.begin(delivery_task_id, lease, worker_id=worker_id,namespace=self._manager.namespace)
        if decision.delivery_task_id!=delivery_task_id:
            raise ValueError("Cleanup claim differs from its delivery identity")
        task_id,begin_result=decision.receipt_task_id,decision.status
        if begin_result == "in_progress":
            await self._observe_in_progress(task_id, lease, worker_id)
            begin_result = "terminal"
        if begin_result == "terminal":
            # Crash after PG commit but before Redis finalization/ACK: replay only
            # the fenced finalization, never call the external adapter again.
            await self._manager.complete_cleanup(lease)
            if orphan_inventory:
                await self._manager.complete_orphan_delivery(delivery_task_id)
            return
        if begin_result != "started":
            raise ValueError(f"Unsupported cleanup begin result: {begin_result!r}")
        try:
            if not lease.external_resource_id and not lease.allocation_id:
                await self._store.finish(task_id, worker_id=worker_id, status="skipped",lease=lease)
                LOGGER.info("resource_cleanup_skipped", extra={
                    "task_id": task_id, "resource_id": lease.resource_id,
                    "reason": "no_external_resource_bound",
                })
                return
            callback = self._callbacks.get(lease.resource_type)
            if callback is None:
                raise NotImplementedError(f"No cleanup adapter for {lease.resource_type}")
            await callback(lease)
        except Exception as exc:
            try:
                await self._store.finish(task_id, worker_id=worker_id, status="failed",
                                         error_type=type(exc).__name__,lease=lease)
            except Exception as record_error:
                LOGGER.error("resource_cleanup_failure_record_failed", extra={"task_id": task_id,
                    "error_type":type(record_error).__name__})
            LOGGER.error("resource_lease_external_cleanup_failed", extra={
                "task_id": delivery_task_id,
                "resource_type": lease.resource_type,
                "resource_id": lease.resource_id,
                "external_resource_id": lease.external_resource_id,
                "error_type": type(exc).__name__,
            })
            raise
        try:
            await self._store.finish(task_id, worker_id=worker_id, status="completed",lease=lease)
        except Exception as exc:
            # The adapter returned successfully. A failed commit/ack does not
            # authorize another dispatch; retain running or committed terminal
            # state for the existing observation/finalization recovery path.
            LOGGER.error("resource_cleanup_result_uncommitted", extra={
                "task_id": task_id,
                "resource_type": lease.resource_type,
                "resource_id": lease.resource_id,
                "external_resource_id": lease.external_resource_id,
                "error_type": type(exc).__name__,
            })
            raise
        await self._manager.complete_cleanup(lease)
        if orphan_inventory:
            await self._manager.complete_orphan_delivery(delivery_task_id)
        LOGGER.info("resource_lease_external_cleanup_completed", extra={
            "task_id": delivery_task_id,
            "resource_type": lease.resource_type,
            "resource_id": lease.resource_id,
            "external_resource_id": lease.external_resource_id,
        })

    async def _observe_in_progress(self, task_id, lease, worker_id):
        callback = self._callbacks.get(lease.resource_type)
        observer = getattr(callback, "query_target", None)
        if observer is not None:
            query_id = await self._store.begin_target_query(task_id, lease,
                namespace=self._manager.namespace, observer_worker_id=worker_id)
            if query_id is None:
                return  # A concurrent completion won before the query intent.
            result = await observer(lease)
            # A requested row with no result survives cancellation/crash or an
            # unconfirmed DB commit; it proves neither dispatch nor absence.
            await self._store.finish_target_query(task_id, lease, query_id, result,
                namespace=self._manager.namespace, observer_worker_id=worker_id)
            if result.cleanup_completion_observation is not None:
                await self._store.complete_observed_absence(task_id, lease, result.cleanup_completion_observation,
                    namespace=self._manager.namespace)
                return
            projector=getattr(callback,"project_closed_scope",None)
            if (projector is not None and lease.resource_type=="browser"
                    and lease.browser_process is None and result.status=="absent"):
                repaired=await projector(lease)
                if repaired:
                    LOGGER.warning("resource_cleanup_projection_repaired_without_completion",extra={
                        "task_id":task_id,"resource_id":lease.resource_id,
                        "receipt_completed":False,"quota_finalized":False})
        LOGGER.info("resource_cleanup_receipt_in_progress", extra={
            "task_id": task_id, "resource_id": lease.resource_id,
            "resource_type": lease.resource_type, "worker_id": worker_id,
        })
        raise TaskDeferred("cleanup receipt is already running")
