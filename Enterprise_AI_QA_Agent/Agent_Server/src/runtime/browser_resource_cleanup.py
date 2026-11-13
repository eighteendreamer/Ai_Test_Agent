"""Host-local cleanup by durable allocation and psutil's PID-reuse-safe handles.

Playwright BrowserType.launch(env=...) marks browser subprocesses. As with the
Docker adapter, a scanner can recover creation that completed before binding.
"""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime,timezone

import psutil

from src.infrastructure.recording_store import PostgresRecordingStore
from src.runtime.postgres_browser_allocation_store import PostgresBrowserAllocationStore
from src.runtime.resource_lease_manager import ExpiredResourceLease
from src.core.request_context import get_request_context
from src.schemas.browser_cleanup_query import (BrowserResourceQueryObservation,BrowserResourceAbsenceObservation,
    browser_allocation_fingerprint,browser_process_identities,browser_cleanup_process_records)
from src.schemas.browser_cleanup_completion import BrowserCleanupCompletionObservation
from src.schemas.framework_approval import approval_value_hash

LOGGER = logging.getLogger(__name__)
ALLOCATION_ENV = "QA_HARNESS_BROWSER_ALLOCATION"
NAMESPACE_ENV = "QA_HARNESS_BROWSER_NAMESPACE"
HOST_ENV = "QA_HARNESS_BROWSER_HOST"


def browser_processes(*, namespace, host_id):
    """Inspect only same-account processes; never emit process environment data."""
    owner = psutil.Process().username()
    matches = []
    inaccessible = 0
    for process in psutil.process_iter():
        try:
            if process.username() != owner:
                continue
            env = process.environ()
            allocation_id = env.get(ALLOCATION_ENV, "")
            if (re.fullmatch(r"[a-f0-9]{32}", allocation_id)
                    and env.get(NAMESPACE_ENV) == namespace and env.get(HOST_ENV) == host_id):
                # Materialize identity before any later destructive operation.
                process.create_time()
                matches.append((allocation_id, process))
        except psutil.NoSuchProcess:
            continue
        except psutil.AccessDenied:
            # System/protected processes are not owned by this browser service.
            # Bound PIDs are checked separately and AccessDenied there is fatal.
            inaccessible += 1
    if inaccessible:
        LOGGER.debug("browser_inventory_inaccessible_processes", extra={"process_count": inaccessible, "host_id": host_id})
    return matches


def process_records(processes):
    result = []
    for _, process in processes:
        try:
            result.append({"pid": process.pid, "created_at": process.create_time()})
        except psutil.NoSuchProcess:
            continue
    return result


class BrowserResourceCleanup:
    def __init__(self, settings, *, allocations=None, namespace="qa",close_handle=None):
        self._settings = settings
        self._allocations = allocations or PostgresBrowserAllocationStore(settings)
        self._namespace = namespace
        self._host_id = settings.orchestration.resource_browser_host_id
        self._recording_cursor = 0
        self._recordings = PostgresRecordingStore(settings)
        self._close_handle=close_handle

    async def query_target(self,lease):
        """Observe this host's original processes without signalling or projecting."""
        def observation(reason,*,error_type=None,proof=None):
            now=proof.observed_at if proof else datetime.now(timezone.utc)
            result=BrowserResourceQueryObservation(status={"processes_absent":"absent","process_present":"present"}.get(reason,"unknown"),
                reason_code=reason,observed_at=now,error_type=error_type,absence_observation=proof)
            LOGGER.info("browser_cleanup_target_observed",extra={"allocation_id":lease.allocation_id,
                "resource_id":lease.resource_id,"host_id":self._host_id,"status":result.status,"reason_code":reason,
                "error_type":error_type,"automatic_replay":False})
            return result
        if lease.resource_type!="browser" or not re.fullmatch(r"[a-f0-9]{32}",lease.allocation_id or ""):
            return observation("identity_unavailable")
        rows=await self._allocations.get_many([lease.allocation_id],namespace=self._namespace)
        allocation=rows.get(lease.allocation_id)
        if allocation is None or ExpiredResourceLease.from_payload(allocation["lease_record"])!=lease.allocation_lease():
            return observation("allocation_identity_mismatch")
        if allocation["host_id"]!=self._host_id:
            return observation("host_mismatch")
        try:
            records=browser_cleanup_process_records(allocation,lease)
            reason=await asyncio.to_thread(self._query_sync,{**allocation,"processes":records})
        except psutil.Error as exc:
            return observation("query_failed",error_type=type(exc).__name__)
        current=(await self._allocations.get_many([lease.allocation_id],namespace=self._namespace)).get(lease.allocation_id)
        fingerprint=browser_allocation_fingerprint(allocation)
        if current is None or browser_allocation_fingerprint(current)!=fingerprint:
            return observation("allocation_identity_mismatch")
        if reason!="processes_absent":
            return observation(reason)
        context=get_request_context()
        targeted=lease.browser_process is not None
        proof=BrowserResourceAbsenceObservation(schema_version=2 if targeted else 1,
            scope="browser_cleanup_process_instance_absence_only" if targeted else "browser_bound_process_set_absence_only",
            allocation_id=lease.allocation_id,lease_namespace=self._namespace,
            host_id=self._host_id,observer_worker_id=str(context.worker_id if context and context.worker_id else "cleanup"),
            allocation_sha256=fingerprint,process_set_sha256=approval_value_hash(records),
            process_count=len(records),observed_at=datetime.now(timezone.utc))
        return observation(reason,proof=proof)

    def _query_sync(self,allocation):
        # Query only the committed PID/create-time set. Global same-account
        # inventory cannot prove descendants or a closed launch lifecycle; that
        # authority is deliberately absent from this observation.
        records=browser_process_identities.validate_python(allocation["processes"])
        if not records:
            return "launch_unconfirmed"
        for record in records:
            try:
                process=psutil.Process(record.pid)
                if process.create_time()!=record.created_at or not process.is_running():
                    continue  # PID reuse proves only that this original process is gone.
                env=process.environ()
                if (env.get(ALLOCATION_ENV)!=allocation["allocation_id"] or env.get(NAMESPACE_ENV)!=self._namespace
                    or env.get(HOST_ENV)!=self._host_id):
                    return "process_identity_unavailable"
                return "process_present"
            except psutil.NoSuchProcess:
                continue
        return "processes_absent"

    async def __call__(self, lease):
        if lease.resource_type != "browser" or not lease.allocation_id:
            raise ValueError("Native browser cleanup requires durable allocation identity")
        allocations = await self._allocations.get_many([lease.allocation_id], namespace=self._namespace)
        allocation = allocations.get(lease.allocation_id)
        if (allocation is None or allocation["host_id"] != self._host_id
            or ExpiredResourceLease.from_payload(allocation["lease_record"])!=lease.allocation_lease()):
            raise ValueError("Browser cleanup ownership or host does not match durable intent")
        if lease.external_resource_id and lease.external_resource_id != lease.allocation_id:
            raise ValueError("Browser external identity does not match allocation")
        if lease.browser_process is None:
            if self._close_handle is not None:
                LOGGER.info("browser_cleanup_local_handle_closing",extra={"allocation_id":lease.allocation_id,
                    "resource_id":lease.resource_id,"session_id":lease.session_id})
                await self._close_handle()
                LOGGER.info("browser_cleanup_local_handle_closed",extra={"allocation_id":lease.allocation_id,
                    "resource_id":lease.resource_id,"session_id":lease.session_id})
            await asyncio.to_thread(self._cleanup_sync, allocation)
            await self._allocations.mark_session_released(allocation)
        else:
            await asyncio.to_thread(self._cleanup_sync,allocation,process_target=lease.browser_process)

    async def project_closed_scope(self, lease, absence):
        """Repair projections and derive completion authority from closed scope plus absence."""
        if lease.browser_process is not None or not lease.allocation_id:
            return None
        if (lease.resource_type!="browser" or lease.external_resource_id!=lease.allocation_id
            or absence.scope!="browser_bound_process_set_absence_only" or absence.schema_version!=1):
            raise ValueError("Browser scope completion requires whole-allocation process absence")
        rows=await self._allocations.get_many([lease.allocation_id],namespace=self._namespace)
        allocation=rows.get(lease.allocation_id)
        if (allocation is None or allocation["host_id"]!=self._host_id
            or ExpiredResourceLease.from_payload(allocation["lease_record"])!=lease.allocation_lease()):
            raise ValueError("Closed scope projection ownership differs from durable intent")
        records=browser_cleanup_process_records(allocation,lease)
        if (absence.allocation_id!=lease.allocation_id or absence.lease_namespace!=self._namespace
            or absence.host_id!=self._host_id or absence.allocation_sha256!=browser_allocation_fingerprint(allocation)
            or absence.process_count!=len(records) or absence.process_set_sha256!=approval_value_hash(records)):
            raise ValueError("Browser scope completion differs from the original process absence")
        result=await self._allocations.project_closed_scope(allocation)
        if not result["scope_closed"]:
            return None
        return BrowserCleanupCompletionObservation(allocation_id=lease.allocation_id,
            lease_namespace=self._namespace,host_id=self._host_id,observer_worker_id=absence.observer_worker_id,
            allocation_sha256=absence.allocation_sha256,process_set_sha256=absence.process_set_sha256,
            process_count=absence.process_count,process_scope_sha256=result["process_scope_sha256"],
            scope_id=result["scope_id"],closure_sha256=result["closure_sha256"],observed_at=absence.observed_at)

    def _cleanup_sync(self, allocation, *, process_target=None):
        allocation_id = allocation["allocation_id"]
        processes = {} if process_target is not None else {process.pid: process for marker, process in browser_processes(
            namespace=self._namespace, host_id=self._host_id) if marker == allocation_id}
        records=[process_target.model_dump()] if process_target is not None else allocation["processes"]
        for record in records:
            try:
                process = psutil.Process(record["pid"])
                if process.create_time() != record["created_at"]:
                    continue  # PID belongs to a new process; never target it.
                env = process.environ()
                if (env.get(ALLOCATION_ENV) != allocation_id or env.get(NAMESPACE_ENV) != self._namespace
                        or env.get(HOST_ENV) != self._host_id):
                    raise ValueError("Browser process marker does not match durable intent")
                processes[process.pid] = process
            except psutil.NoSuchProcess:
                continue
        # Descendants are captured from validated parents, not from process names.
        for process in list(processes.values()) if process_target is None else ():
            try:
                processes.update({child.pid: child for child in process.children(recursive=True)})
            except psutil.NoSuchProcess:
                continue
        for process in processes.values():
            try:
                process.kill()  # psutil rechecks PID reuse before signalling.
            except psutil.NoSuchProcess:
                continue
        _, alive = psutil.wait_procs(list(processes.values()),
                                    timeout=self._settings.orchestration.resource_browser_cleanup_timeout_seconds)
        if alive:
            raise TimeoutError("Browser processes did not exit after cleanup")
        remaining = (self._query_sync({**allocation,"processes":records})!="processes_absent"
            if process_target is not None else [p for marker,p in browser_processes(
                namespace=self._namespace,host_id=self._host_id) if marker==allocation_id])
        if remaining:
            raise RuntimeError("Browser allocation still has live processes; cleanup must retry")
        LOGGER.info("browser_process_cleanup_completed", extra={
            "allocation_id": allocation_id, "host_id": self._host_id, "process_count": len(processes),
            "cleanup_scope":"process_instance" if process_target is not None else "allocation",
        })

    async def reconcile(self, manager):
        if manager.namespace != self._namespace:
            raise ValueError("Browser inventory namespace mismatch")
        processes = await asyncio.to_thread(browser_processes, namespace=self._namespace, host_id=self._host_id)
        allocations = await self._allocations.get_many(list({marker for marker, _ in processes}), namespace=self._namespace)
        count = 0
        for marker, process in processes:
            allocation = allocations.get(marker)
            if allocation is None or allocation["host_id"] != self._host_id:
                LOGGER.warning("browser_inventory_unverified_resource", extra={"allocation_id": marker})
                continue
            try:
                created_at=process.create_time()
                identity = f"{process.pid}_{int(created_at * 1000000)}"
            except psutil.NoSuchProcess:
                continue
            payload = {**allocation["lease_record"], "schema_version": 2, "task_type": "cleanup_task",
                       "browser_process_pid":process.pid,"browser_process_created_at":created_at,
                       "task_id": f"task_browser_orphan_{marker}_{identity}", "cleanup_reason": "orphan_inventory",
                       "created_at": allocation["created_at"].isoformat()}
            if await manager.enqueue_orphan_cleanup(payload, stream=self._settings.orchestration.browser_cleanup_task_stream):
                count += 1
        batch_size = self._settings.orchestration.resource_browser_reconcile_batch_size
        recordings = await self._allocations.pending_recordings(namespace=self._namespace, host_id=self._host_id,
            after_generation=self._recording_cursor, limit=batch_size)
        for allocation in recordings:
            marker = allocation["allocation_id"]
            payload = {**allocation["lease_record"], "schema_version": 1, "task_type": "cleanup_task",
                       "task_id": f"task_browser_recording_{marker}", "cleanup_reason": "orphan_inventory",
                       "created_at": allocation["created_at"].isoformat()}
            if await manager.enqueue_orphan_cleanup(payload, stream=self._settings.orchestration.browser_cleanup_task_stream):
                count += 1
            self._recording_cursor = int(allocation["generation"])
        if len(recordings) < batch_size:
            self._recording_cursor = 0
        count += await self._recordings.recover_unbound_launches(
            namespace=self._namespace, host_id=self._host_id, limit=batch_size)
        return count
