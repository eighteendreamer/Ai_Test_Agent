"""Durable cleanup receipts; a successful Stream delivery is ACKed after commit."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import asdict
from typing import Any
from uuid import uuid4

from psycopg import sql

from src.core.config import Settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_identifiers import derived_postgres_table, postgres_index_name, postgres_relation_sql
from src.runtime.resource_lease_manager import ExpiredResourceLease
from src.schemas.resource_cleanup import (DockerResourceAbsenceObservation, DockerResourceQueryObservation,
    ResourceCleanupReconciliation, ResourceCleanupTargetQueryRequest, ResourceCleanupClaim,
    cleanup_query_request_adapter,cleanup_query_result_adapter)
from src.schemas.browser_cleanup_query import (BrowserCleanupTargetQueryRequest,BrowserResourceQueryObservation,
    BrowserProcessIdentity,browser_allocation_fingerprint,browser_cleanup_process_records)
from src.schemas.browser_cleanup_completion import BrowserCleanupCompletionObservation
from src.schemas.browser_process_scope import BrowserAllocationProcessScope,browser_scope_allocation_hash
from src.schemas.framework_approval import approval_value_hash
from src.schemas.resource_cleanup_receipt import (CLEANUP_RECEIPT_LEASE_FIELDS,cleanup_result_commit,
    validate_cleanup_result_commit,cleanup_record_version,frozen_cleanup_query_receipt)


LOGGER = logging.getLogger(__name__)


class CleanupOperationIdentityDrift(ValueError):
    def __init__(self,message,*,reason_code="receipt_identity_drift"):
        self.reason_code=reason_code
        super().__init__(message)

_RECEIPT_IDENTITY_FIELDS = CLEANUP_RECEIPT_LEASE_FIELDS


def _lease_record(lease: ExpiredResourceLease) -> dict[str, Any]:
    record = asdict(lease)
    record.pop("lease_token", None)
    for field in ("browser_process_pid","browser_process_created_at"):
        if record[field] is None:
            record.pop(field)
    return record


def _operation_identity(record):
    return {key:record.get(key) for key in ("resource_type","resource_id","allocation_id","external_resource_id","fencing_token",
        "browser_process_pid","browser_process_created_at")}


def _allocation_identity(record):
    identity=_operation_identity(record)
    identity.pop("browser_process_pid")
    identity.pop("browser_process_created_at")
    if identity["allocation_id"]:
        identity.pop("external_resource_id")
    return identity


def _receipt_identity_matches(lease: ExpiredResourceLease, record: Any, *, namespace=None) -> bool:
    return _record_identity_matches(_lease_record(lease), record, namespace=namespace)


def _absence_namespace_matches(record, namespace):
    # Adapter returns and legacy unscoped reads carry no namespace assertion.
    if namespace is None or "absence_observation" not in record:
        return True
    observation = record["absence_observation"]
    return isinstance(observation, dict) and observation.get("lease_namespace") == namespace


def _validate_process_identity(record):
    if record.get("browser_process_pid") is not None or record.get("browser_process_created_at") is not None:
        if record.get("resource_type")!="browser" or not record.get("allocation_id"):
            raise ValueError("Cleanup process identity has no browser allocation")
        BrowserProcessIdentity(pid=record.get("browser_process_pid"),created_at=record.get("browser_process_created_at"))


def _query_absence_matches(lease, namespace, observer_worker_id, observation):
    absence = observation.absence_observation
    if isinstance(observation,BrowserResourceQueryObservation):
        return absence is None or (lease.resource_type=="browser" and absence.allocation_id==lease.allocation_id
            and lease.external_resource_id==lease.allocation_id and absence.lease_namespace==namespace
            and absence.observer_worker_id==observer_worker_id)
    return absence is None or (absence.container_id == lease.external_resource_id
        and absence.allocation_id == lease.allocation_id and absence.lease_namespace == namespace
        and absence.observer_worker_id == observer_worker_id)


def _record_identity_matches(expected: dict[str, Any], record: Any, *, namespace=None) -> bool:
    if not isinstance(record, dict) or not _absence_namespace_matches(record, namespace):
        return False
    try:
        cleanup_record_version(record)
        _validate_process_identity(record)
    except ValueError:
        return False
    if not all(record.get(field) == expected.get(field) for field in _RECEIPT_IDENTITY_FIELDS):
        return False
    if "absence_observation" in record:
        try:
            if expected.get("resource_type")=="docker":
                observation = DockerResourceAbsenceObservation.model_validate_json(json.dumps(record["absence_observation"]))
                return (observation.container_id==expected.get("external_resource_id")
                    and observation.allocation_id==expected.get("allocation_id"))
            observation = BrowserCleanupCompletionObservation.model_validate_json(json.dumps(record["absence_observation"]))
        except (TypeError, ValueError):
            return False
        return (expected.get("resource_type")=="browser" and expected.get("browser_process_pid") is None
            and expected.get("browser_process_created_at") is None
            and observation.allocation_id==expected.get("allocation_id"))
    return True


def reconcile_cleanup_receipt(
    task_id: str,
    lease: ExpiredResourceLease,
    receipt: dict[str, Any] | None,
    *,
    namespace: str | None = None,
) -> ResourceCleanupReconciliation:
    """Classify a durable cleanup receipt without calling an external adapter.

    A missing, running, or failed receipt is deliberately ``unknown``.  The
    cleanup callback may have reached the external system before the process
    stopped, so this read-only view never turns those states into a retry grant.
    """
    base = {
        "schema_version":2 if lease.browser_process is not None else 1,
        "browser_process_pid":lease.browser_process_pid,
        "browser_process_created_at":lease.browser_process_created_at,
        "task_id": task_id,
        "receipt_task_id": receipt.get("task_id") if receipt is not None and isinstance(receipt.get("task_id"),str)
            and receipt["task_id"] else None,
        "resource_id": lease.resource_id,
        "resource_type": lease.resource_type,
        "external_resource_id": lease.external_resource_id,
        "allocation_id": lease.allocation_id,
    }
    if receipt is None:
        return ResourceCleanupReconciliation(
            **base,
            status="unknown",
            attempts=0,
            reason_code="receipt_missing",
        )

    raw_status = receipt.get("status")
    attempts = receipt.get("attempts", 0)
    valid_attempts = type(attempts) is int and attempts >= 0
    identity_ok = (
        receipt.get("task_id") == task_id
        and _receipt_identity_matches(lease, receipt.get("record"), namespace=namespace)
        and valid_attempts
    )
    try:
        validate_cleanup_result_commit(receipt)
    except ValueError:
        identity_ok=False
    if not identity_ok:
        return ResourceCleanupReconciliation(
            **base,
            status="drifted",
            receipt_status=raw_status if raw_status in {"running", "completed", "skipped", "failed"} else None,
            attempts=attempts if valid_attempts else 0,
            worker_id=receipt.get("worker_id") if isinstance(receipt.get("worker_id"), str) else None,
            error_type=receipt.get("error_type") if isinstance(receipt.get("error_type"), str) else None,
            completed_at=receipt.get("completed_at") if isinstance(receipt.get("completed_at"), type(None)) else None,
            reason_code="receipt_identity_drift",
        )

    common = {
        "receipt_status": raw_status,
        "attempts": attempts,
        "worker_id": receipt.get("worker_id"),
        "error_type": receipt.get("error_type"),
        "completed_at": receipt.get("completed_at"),
    }
    if raw_status == "completed":
        return ResourceCleanupReconciliation(
            **base,
            **common,
            status="completed",
            terminal_status="completed",
            reason_code="receipt_completed",
        )
    if raw_status == "skipped":
        return ResourceCleanupReconciliation(
            **base,
            **common,
            status="completed",
            terminal_status="skipped",
            reason_code="receipt_skipped",
        )
    if raw_status == "running":
        return ResourceCleanupReconciliation(
            **base,
            **common,
            status="unknown",
            reason_code="receipt_running",
        )
    if raw_status == "failed":
        return ResourceCleanupReconciliation(
            **base,
            **common,
            status="unknown",
            reason_code="receipt_failed",
        )
    return ResourceCleanupReconciliation(
        **base,
        status="drifted",
        attempts=attempts,
        worker_id=receipt.get("worker_id") if isinstance(receipt.get("worker_id"), str) else None,
        error_type=receipt.get("error_type") if isinstance(receipt.get("error_type"), str) else None,
        reason_code="receipt_status_invalid",
    )


class PostgresResourceCleanupStore:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._table = sql.Identifier(settings.database.postgres_resource_cleanup_table)
        queries = derived_postgres_table(postgres_relation_sql((settings.database.postgres_resource_cleanup_table,)), "query")
        self._queries = sql.SQL(queries)
        self._query_page_index = sql.SQL(postgres_index_name(queries, "page"))

    async def initialize(self) -> None:
        await asyncio.to_thread(self._initialize_sync)

    def _initialize_sync(self) -> None:
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("""
                CREATE TABLE IF NOT EXISTS {} (
                    task_id TEXT PRIMARY KEY,
                    record JSONB NOT NULL,
                    status TEXT NOT NULL,
                    worker_id TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 1,
                    error_type TEXT,
                    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                    completed_at TIMESTAMPTZ
                )
            """).format(self._table))
            # No upstream counterpart (checked: cleanup receipts, model response
            # observations, Runner journal, v4 section 8.1): read-only target
            # queries need intent/result history, not a second execution queue.
            cur.execute(sql.SQL("""
                CREATE TABLE IF NOT EXISTS {} (
                    query_id TEXT PRIMARY KEY,
                    sequence BIGSERIAL NOT NULL UNIQUE,
                    task_id TEXT NOT NULL REFERENCES {}(task_id) ON DELETE CASCADE,
                    request JSONB NOT NULL,
                    result JSONB,
                    requested_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
                    recorded_at TIMESTAMPTZ,
                    CHECK ((result IS NULL) = (recorded_at IS NULL))
                )
            """).format(self._queries, self._table))
            cur.execute(sql.SQL("CREATE INDEX IF NOT EXISTS {} ON {} (task_id, sequence)").format(
                self._query_page_index, self._queries))

    async def begin(
        self,
        task_id: str,
        lease: ExpiredResourceLease,
        *,
        worker_id: str,
        namespace: str | None = None,
    ) -> ResourceCleanupClaim:
        """Claim one cleanup delivery without taking over an active receipt.

        Delivery ownership is provided by RedisTaskWorker. Source identity also
        binds normal/orphan deliveries to one receipt under a short SQL lock;
        an alias grants no external dispatch. Unknown failed commands stay failed.

        ``in_progress`` is deliberately distinct from ``terminal``. A second
        delivery cannot infer that an active external cleanup stopped, so it must
        remain pending unless a separately committed target observation closes
        the same receipt. It grants neither callback nor quota-release authority.
        """
        return await asyncio.to_thread(self._begin_sync, task_id, lease, worker_id, namespace)

    async def completed(self, task_id: str, *, allocation_id: str, lease=None, namespace=None) -> bool:
        return await asyncio.to_thread(self._completed_sync, task_id, allocation_id, lease, namespace)

    @staticmethod
    def _query_request(lease, namespace, observer_worker_id, *, failure_receipt_sha256=None,
        browser_binding=None,original_receipt_sha256=None,original_receipt=None,browser_query_version=None):
        if lease.resource_type=="browser" and browser_binding is not None:
            version=browser_query_version or (6 if lease.browser_process is not None else 5)
            return BrowserCleanupTargetQueryRequest(schema_version=version,scope="resource_cleanup_target_query_only",
                method="psutil_allocation_pid_create_time",lease=_lease_record(lease),lease_namespace=namespace,
                observer_worker_id=observer_worker_id,original_receipt_sha256=original_receipt_sha256,
                original_receipt=original_receipt,
                **browser_binding).model_dump(mode="json")
        if lease.resource_type != "docker" or not namespace or not observer_worker_id:
            raise ValueError("Target query requires a Docker lease, namespace and observer identity")
        return ResourceCleanupTargetQueryRequest(schema_version=2 if failure_receipt_sha256 else 1,
            scope="resource_cleanup_target_query_only", method="docker_ps_all_full_id", lease=_lease_record(lease),
            lease_namespace=namespace, observer_worker_id=observer_worker_id,
            failure_receipt_sha256=failure_receipt_sha256).model_dump(mode="json")

    def _receipt(self, cur, task_id, *, lock=False,validate_result=True):
        cur.execute(sql.SQL("SELECT r.*,to_jsonb(r) AS original FROM {} r WHERE task_id=%s" +
            (" FOR UPDATE" if lock else "")).format(self._table), (task_id,))
        row=cur.fetchone()
        if row is not None and validate_result:
            try:
                validate_cleanup_result_commit(row)
            except ValueError as exc:
                raise CleanupOperationIdentityDrift("Cleanup receipt result commit is malformed") from exc
        return row

    def _browser_query_binding(self,cur,lease,namespace):
        table=sql.Identifier(self._settings.database.postgres_browser_allocation_table)
        cur.execute(sql.SQL("SELECT * FROM {} WHERE allocation_id=%s AND lease_namespace=%s").format(table),
            (lease.allocation_id,namespace))
        allocation=cur.fetchone()
        if allocation is None or ExpiredResourceLease.from_payload(allocation["lease_record"])!=lease.allocation_lease():
            raise ValueError("Browser query allocation identity differs from its original")
        records=browser_cleanup_process_records(allocation,lease)
        return {"host_id":allocation["host_id"],"allocation_sha256":browser_allocation_fingerprint(allocation),
            "process_set_sha256":approval_value_hash(records),"process_count":len(records)}

    def _browser_scope_completion_observation(self,cur,lease,namespace,request,result,query_row,*,lock_allocation=False):
        if (lease.resource_type!="browser" or lease.browser_process is not None
            or not isinstance(request,BrowserCleanupTargetQueryRequest) or request.schema_version!=5
            or not isinstance(result,BrowserResourceQueryObservation) or result.status!="absent"
            or result.absence_observation is None or query_row["recorded_at"] is None):
            return None
        absence=result.absence_observation
        if absence.scope!="browser_bound_process_set_absence_only" or absence.schema_version!=1:
            return None
        table=sql.Identifier(self._settings.database.postgres_browser_allocation_table)
        lock_sql=sql.SQL(" FOR UPDATE") if lock_allocation else sql.SQL("")
        cur.execute(sql.SQL("SELECT * FROM {} WHERE allocation_id=%s AND lease_namespace=%s").format(table)+lock_sql,
            (lease.allocation_id,namespace))
        allocation=cur.fetchone()
        if (allocation is None or allocation["host_id"]!=request.host_id
            or ExpiredResourceLease.from_payload(allocation["lease_record"])!=lease.allocation_lease()):
            raise ValueError("Browser completion allocation differs from its original lease")
        records=browser_cleanup_process_records(allocation,lease)
        fingerprint=browser_allocation_fingerprint(allocation)
        if (request.allocation_sha256!=fingerprint or absence.allocation_sha256!=fingerprint
            or request.process_set_sha256!=approval_value_hash(records)
            or request.process_set_sha256!=absence.process_set_sha256
            or request.process_count!=len(records) or absence.process_count!=len(records)
            or request.host_id!=absence.host_id or request.observer_worker_id!=absence.observer_worker_id
            or request.lease_namespace!=namespace or absence.lease_namespace!=namespace):
            raise ValueError("Browser completion process absence differs from its frozen query")
        raw_scope=allocation.get("process_scope")
        if raw_scope is None:
            return None
        scope=BrowserAllocationProcessScope.model_validate_json(json.dumps(raw_scope))
        if scope.state!="closed":
            return None
        if scope.allocation_sha256!=browser_scope_allocation_hash(allocation):
            raise ValueError("Browser native closure differs from its original allocation")
        return BrowserCleanupCompletionObservation(allocation_id=lease.allocation_id,
            lease_namespace=namespace,host_id=allocation["host_id"],observer_worker_id=request.observer_worker_id,
            allocation_sha256=fingerprint,process_set_sha256=approval_value_hash(records),process_count=len(records),
            process_scope_sha256=approval_value_hash(scope.model_dump(mode="json")),scope_id=scope.scope.scope_id,
            closure_sha256=approval_value_hash(scope.closure.model_dump(mode="json")),observed_at=absence.observed_at)

    def _operation_receipt(self,cur,task_id,lease,*,namespace,lock=False):
        record=_lease_record(lease)
        delivered=self._receipt(cur,task_id,lock=lock)
        if delivered is not None and not _record_identity_matches(record,delivered["record"],namespace=namespace):
            raise CleanupOperationIdentityDrift(f"Cleanup receipt identity differs for task {task_id}")
        identity=_operation_identity(record)
        allocation_identity=_allocation_identity(record)
        cur.execute(sql.SQL("SELECT r.*,to_jsonb(r) AS original FROM {} r WHERE record @> %s::jsonb ORDER BY task_id"+
            (" FOR UPDATE" if lock else "")).format(self._table),
            (json.dumps({k:v for k,v in allocation_identity.items() if v is not None}),))
        candidates=[row for row in cur.fetchall() if _allocation_identity(row["record"])==allocation_identity]
        for row in candidates:
            try:
                _validate_process_identity(row["record"])
            except ValueError as exc:
                raise CleanupOperationIdentityDrift("Cleanup receipt identity is malformed") from exc
        def overlaps(other):
            # Distinct explicit instances cannot act on each other. An unknown
            # allocation-wide command still overlaps every instance in it.
            return not (identity["browser_process_pid"] is not None and other["browser_process_pid"] is not None
                and (identity["browser_process_pid"],identity["browser_process_created_at"])!=
                    (other["browser_process_pid"],other["browser_process_created_at"]))
        if any(_operation_identity(row["record"])!=identity and overlaps(_operation_identity(row["record"]))
            and row["status"] in {"running","failed"} for row in candidates):
            raise CleanupOperationIdentityDrift("Cleanup allocation has an unresolved operation with a different target binding")
        # A completed empty inventory scan never proves a later immutable target
        # absent. Its orphan remains a separate operation, as in existing Docker recovery.
        matches=[row for row in candidates if _operation_identity(row["record"])==identity]
        if len(matches)>1:
            LOGGER.warning("resource_cleanup_operation_ambiguous",extra={"task_id":task_id,"resource_id":lease.resource_id})
            raise CleanupOperationIdentityDrift("Cleanup external operation has ambiguous historical receipts",
                reason_code="receipt_operation_ambiguous")
        for row in candidates:
            try:
                validate_cleanup_result_commit(row)
            except ValueError as exc:
                raise CleanupOperationIdentityDrift("Cleanup receipt result commit is malformed") from exc
        if matches and not _record_identity_matches(record,matches[0]["record"],namespace=namespace):
            raise CleanupOperationIdentityDrift("Cleanup external operation source identity differs")
        return matches[0] if matches else None

    def _validate_query(self, row, lease, namespace, receipt, cur):
        request=cleanup_query_request_adapter.validate_json(json.dumps(row["request"]))
        if isinstance(request,BrowserCleanupTargetQueryRequest):
            if request.schema_version<5 and cleanup_record_version(receipt["record"])==2:
                raise ValueError("Browser query receipt format downgrade")
            original=frozen_cleanup_query_receipt(request.original_receipt_sha256,request.original_receipt,receipt)
            if original["task_id"]!=row["task_id"] or original["task_id"]!=receipt["task_id"]:
                raise ValueError("Browser query frozen receipt task identity differs")
            expected=self._query_request(lease,namespace,request.observer_worker_id,
                browser_binding=self._browser_query_binding(cur,lease,namespace),
                original_receipt_sha256=approval_value_hash(original),
                original_receipt=request.original_receipt,browser_query_version=request.schema_version)
        else:
            expected=self._query_request(lease,namespace,request.observer_worker_id,
                failure_receipt_sha256=request.failure_receipt_sha256)
        if row["request"]!=expected:
            raise ValueError("Persisted cleanup query identity differs")
        if request.schema_version==2 and (receipt["status"]!="failed"
            or request.failure_receipt_sha256!=approval_value_hash(receipt["original"])):
            raise ValueError("Cleanup query failed original changed")
        result=None
        if row["result"] is not None:
            result=cleanup_query_result_adapter.validate_json(json.dumps(row["result"]))
            if isinstance(result,BrowserResourceQueryObservation)!=isinstance(request,BrowserCleanupTargetQueryRequest):
                raise ValueError("Cleanup query result resource kind differs")
            if not _query_absence_matches(lease,namespace,request.observer_worker_id,result):
                raise ValueError("Persisted cleanup query evidence differs")
            if isinstance(request,BrowserCleanupTargetQueryRequest) and result.absence_observation is not None:
                absence=result.absence_observation
                if absence.host_id!=request.host_id or absence.allocation_sha256!=request.allocation_sha256:
                    raise ValueError("Browser query absence differs from its frozen allocation")
                if absence.process_count!=request.process_count or absence.process_set_sha256!=request.process_set_sha256:
                    raise ValueError("Browser query process set differs from its original")
                if (absence.scope=="browser_cleanup_process_instance_absence_only")!=(request.schema_version in {4,6}):
                    raise ValueError("Browser query absence scope differs from its original")
        return request,result

    def _failure_resolution(self, cur, task_id, lease, namespace, receipt, *, observation=None):
        # Reuse the running cleanup's immutable query history. A failed command
        # stays failed; only exact target absence permits fenced finalization.
        if receipt["status"]!="failed" or namespace is None:
            return None
        if lease.resource_type=="browser":
            resolved=self._browser_scope_completion_query(cur,task_id,lease,namespace,receipt,observation)
            return resolved[0] if resolved is not None else None
        cur.execute(sql.SQL("SELECT * FROM {} WHERE task_id=%s ORDER BY sequence").format(self._queries), (task_id,))
        resolved=None
        for row in cur.fetchall():
            request,result=self._validate_query(row,lease,namespace,receipt,cur)
            if (request.schema_version==2 and result is not None and result.absence_observation is not None
                and (observation is None or result.absence_observation.model_dump(mode="json")==observation)):
                resolved=resolved or row
        return resolved

    def _browser_scope_completion_query(self,cur,task_id,lease,namespace,receipt,expected=None,*,lock_allocation=False):
        cur.execute(sql.SQL("SELECT * FROM {} WHERE task_id=%s ORDER BY sequence DESC").format(self._queries),(task_id,))
        for row in cur.fetchall():
            request,result=self._validate_query(row,lease,namespace,receipt,cur)
            if not isinstance(request,BrowserCleanupTargetQueryRequest):
                continue
            proof=self._browser_scope_completion_observation(cur,lease,namespace,request,result,row,
                lock_allocation=lock_allocation)
            if proof is not None and (expected is None or proof.model_dump(mode="json")==expected):
                return row,proof,request,result
        return None

    async def begin_target_query(self, task_id: str, lease: ExpiredResourceLease, *,
                                 namespace: str, observer_worker_id: str) -> str | None:
        query_id = uuid4().hex
        def begin():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                row = self._receipt(cur,task_id,lock=True)
                if row is None or not _receipt_identity_matches(lease, row["record"], namespace=namespace):
                    raise ValueError("Cleanup query receipt identity differs")
                if row["status"] in {"completed", "skipped"}:
                    return None
                if row["status"] not in {"running","failed"}:
                    raise ValueError("Target query requires an unresolved cleanup receipt")
                validate_cleanup_result_commit(row)
                if lease.resource_type=="browser":
                    request=self._query_request(lease,namespace,observer_worker_id,
                        browser_binding=self._browser_query_binding(cur,lease,namespace),
                        original_receipt_sha256=approval_value_hash(row["original"]),original_receipt=row["original"])
                else:
                    request=self._query_request(lease,namespace,observer_worker_id,
                        failure_receipt_sha256=approval_value_hash(row["original"]) if row["status"]=="failed" else None)
                cur.execute(sql.SQL("INSERT INTO {} (query_id,task_id,request) VALUES (%s,%s,%s::jsonb)").format(
                    self._queries), (query_id, task_id, json.dumps(request)))
                current_receipt=self._receipt(cur,task_id)
                cur.execute(sql.SQL("SELECT * FROM {} WHERE query_id=%s").format(self._queries),(query_id,))
                current_query=cur.fetchone()
                current_request,_=self._validate_query(current_query,lease,namespace,current_receipt,cur)
                if (not _receipt_identity_matches(lease,current_receipt["record"],namespace=namespace)
                    or current_request.model_dump(mode="json")!=request or current_query["task_id"]!=task_id
                    or current_query["result"] is not None or current_query["recorded_at"] is not None):
                    raise ValueError("Cleanup query request changed during its transaction")
            return query_id
        result = await asyncio.to_thread(begin)
        LOGGER.info("resource_cleanup_target_query_requested" if result else "resource_cleanup_target_query_superseded",
            extra={"task_id": task_id, "query_id": result, "resource_id": lease.resource_id,
                "observer_worker_id": observer_worker_id})
        return result

    async def finish_target_query(self, task_id: str, lease: ExpiredResourceLease, query_id: str,
                                  observation, *, namespace: str,
                                  observer_worker_id: str) -> None:
        observation = cleanup_query_result_adapter.validate_json(observation.model_dump_json())
        if not _query_absence_matches(lease, namespace, observer_worker_id, observation):
            raise ValueError("Target query absence evidence differs from its request")
        result = observation.model_dump(mode="json")
        def finish():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                receipt = self._receipt(cur,task_id,lock=True)
                if receipt is None or not _receipt_identity_matches(lease, receipt["record"], namespace=namespace):
                    raise ValueError("Cleanup query receipt identity differs")
                cur.execute(sql.SQL("SELECT * FROM {} WHERE query_id=%s FOR UPDATE").format(
                    self._queries), (query_id,))
                row = cur.fetchone()
                if row is None or row["task_id"] != task_id:
                    raise ValueError("Cleanup query request identity differs")
                request,_=self._validate_query(row,lease,namespace,receipt,cur)
                if request.observer_worker_id!=observer_worker_id:
                    raise ValueError("Cleanup query observer identity differs")
                if row["result"] is not None:
                    if row["result"] != result:
                        raise ValueError("Cleanup query result is immutable")
                    return False
                cur.execute(sql.SQL("UPDATE {} SET result=%s::jsonb,recorded_at=clock_timestamp() WHERE query_id=%s").format(
                    self._queries), (json.dumps(result), query_id))
                # SQL triggers are part of this transaction too. Re-read both
                # originals and query postimage before accepting a durable proof.
                current_receipt=self._receipt(cur,task_id)
                cur.execute(sql.SQL("SELECT * FROM {} WHERE query_id=%s").format(self._queries),(query_id,))
                current_query=cur.fetchone()
                current_request,_=self._validate_query(current_query,lease,namespace,current_receipt,cur)
                if (current_request!=request or current_query["result"]!=result
                    or current_query["task_id"]!=task_id or current_query["recorded_at"] is None):
                    raise ValueError("Cleanup query result changed during its transaction")
            return True
        committed = await asyncio.to_thread(finish)
        LOGGER.info("resource_cleanup_target_query_recorded" if committed else "resource_cleanup_target_query_reused",
            extra={"task_id": task_id, "query_id": query_id,
            "resource_id": lease.resource_id, "status": observation.status, "reason_code": observation.reason_code,
            "observer_worker_id": observer_worker_id})

    async def list_target_queries(self, task_id: str, lease: ExpiredResourceLease, *, namespace: str,
                                  after_sequence: int = 0, limit: int = 100) -> list[dict[str, Any]]:
        if type(after_sequence) is not int or after_sequence < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError("Invalid cleanup query history page")
        def read():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                receipt = self._receipt(cur,task_id)
                if receipt is None or not _receipt_identity_matches(lease, receipt["record"], namespace=namespace):
                    raise ValueError("Cleanup query receipt identity differs")
                cur.execute(sql.SQL("SELECT * FROM {} WHERE task_id=%s AND sequence>%s ORDER BY sequence LIMIT %s").format(
                    self._queries), (task_id, after_sequence, limit))
                rows = [dict(row) for row in cur.fetchall()]
                for row in rows:
                    self._validate_query(row,lease,namespace,receipt,cur)
            return rows
        return await asyncio.to_thread(read)

    async def reconcile(
        self,
        task_id: str,
        lease: ExpiredResourceLease,
        *, namespace: str | None = None,
    ) -> ResourceCleanupReconciliation:
        """Read one receipt without taking an owner, lease, or row lock."""
        result = await asyncio.to_thread(self._reconcile_sync,task_id,lease,namespace)
        LOGGER.log(
            logging.WARNING if result.status in {"unknown", "drifted"} else logging.INFO,
            "resource_cleanup_receipt_reconciled",
            extra={
                "task_id": result.task_id,
                "resource_id": result.resource_id,
                "resource_type": result.resource_type,
                "status": result.status,
                "reason_code": result.reason_code,
                "receipt_status": result.receipt_status,
                "attempts": result.attempts,
            },
        )
        return result

    def _reconcile_sync(self, task_id, lease, namespace):
        with postgres_connect(self._settings) as conn,conn.cursor() as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            receipt=self._receipt(cur,task_id,validate_result=False)
            result=reconcile_cleanup_receipt(task_id,lease,dict(receipt) if receipt is not None else None,
                namespace=namespace)
            if result.status=="drifted":
                return result
            try:
                receipt=self._operation_receipt(cur,task_id,lease,namespace=namespace)
            except CleanupOperationIdentityDrift as exc:
                return ResourceCleanupReconciliation(**{**result.model_dump(),"status":"drifted",
                    "reason_code":exc.reason_code,"terminal_status":None})
            if receipt is not None:
                result=reconcile_cleanup_receipt(receipt["task_id"],lease,dict(receipt),
                    namespace=namespace).model_copy(update={"task_id":task_id})
            if result.status=="unknown" and receipt is not None and receipt["status"]=="failed":
                query=self._failure_resolution(cur,receipt["task_id"],lease,namespace,receipt)
                if query is not None:
                    if lease.resource_type=="browser":
                        completion=self._browser_scope_completion_query(
                            cur,receipt["task_id"],lease,namespace,receipt)
                        if completion is None or completion[0]["query_id"]!=query["query_id"]:
                            raise ValueError("Browser reconciliation lost its closed-scope query proof")
                        observed=completion[3]
                        absence_scope=completion[1].scope
                    else:
                        observed=DockerResourceQueryObservation.model_validate_json(json.dumps(query["result"]))
                        absence_scope="docker_container_absence_only"
                    return ResourceCleanupReconciliation(**{**result.model_dump(),"status":"observed_absent","reason_code":"failed_receipt_target_absent",
                        "target_query_id":query["query_id"],"target_observed_at":observed.observed_at,
                        "target_absence_scope":absence_scope})
            return result

    def _read_sync(self, task_id: str) -> dict[str, Any] | None:
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("""
                SELECT r.*,to_jsonb(r) AS original
                FROM {} r
                WHERE task_id = %s
            """).format(self._table), (task_id,))
            row = cur.fetchone()
        return dict(row) if row is not None else None

    def _completed_sync(self, task_id, allocation_id, lease=None, namespace=None):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            if lease is not None:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                if lease.allocation_id!=allocation_id:
                    raise ValueError("Cleanup completion allocation identity differs")
                receipt=self._operation_receipt(cur,task_id,lease,namespace=namespace)
                return bool(receipt is not None and (receipt["status"]=="completed"
                    or self._failure_resolution(cur,receipt["task_id"],lease,namespace,receipt)))
            receipt=self._receipt(cur,task_id)
            if receipt is None:
                return False
            validate_cleanup_result_commit(receipt)
            if not _absence_namespace_matches(receipt["record"], namespace):
                raise CleanupOperationIdentityDrift("Cleanup completion namespace identity differs")
            return (receipt["status"]=="completed" and receipt["record"].get("allocation_id")==allocation_id
                and receipt["record"].get("browser_process_pid") is None
                and receipt["record"].get("browser_process_created_at") is None)

    def _begin_sync(
        self,
        task_id: str,
        lease: ExpiredResourceLease,
        worker_id: str,
        namespace: str | None = None,
    ) -> ResourceCleanupClaim:
        record={**_lease_record(lease),"receipt_schema_version":2}
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            # Same physical-table, transaction-scoped lock rule as plan revision
            # and Memory evidence. Delivery IDs do not identify an external effect.
            cur.execute("SELECT %s::regclass::oid AS table_oid",
                (postgres_relation_sql((self._settings.database.postgres_resource_cleanup_table,)),))
            digest=approval_value_hash({"resource":"resource_cleanup_operation_v1",
                "table_oid":int(cur.fetchone()["table_oid"]),"operation":_allocation_identity(record)})
            key=int(digest[:16],16)
            if key>=1<<63:
                key-=1<<64
            cur.execute("SELECT pg_catalog.pg_advisory_xact_lock(%s::bigint)",(key,))
            existing=self._operation_receipt(cur,task_id,lease,namespace=namespace,lock=True)
            def result(status,receipt_id):
                return ResourceCleanupClaim(status=status,delivery_task_id=task_id,receipt_task_id=receipt_id)
            if existing is not None:
                receipt_id=existing["task_id"]
                if receipt_id!=task_id:
                    LOGGER.info("resource_cleanup_delivery_bound_to_original",extra={"task_id":task_id,
                        "recovery_source":receipt_id,"resource_id":lease.resource_id,"automatic_replay":False})
                if existing["status"] in {"completed","skipped"}:
                    return result("terminal",receipt_id)
                if existing["status"]=="running":
                    return result("in_progress",receipt_id)
                if existing["status"]!="failed":
                    raise ValueError(f"Cleanup receipt has unsupported status for task {receipt_id}")
                resolved=self._failure_resolution(cur,receipt_id,lease,namespace,existing)
                LOGGER.info("resource_cleanup_failed_absence_reused" if resolved else "resource_cleanup_failed_requires_reconciliation",
                    extra={"task_id":receipt_id,"resource_id":record["resource_id"],"automatic_replay":False})
                return result("terminal" if resolved else "in_progress",receipt_id)
            cur.execute(sql.SQL("""
                INSERT INTO {table} (task_id, record, status, worker_id)
                VALUES (%s, %s::jsonb, 'running', %s)
                ON CONFLICT (task_id) DO NOTHING
                RETURNING task_id
            """).format(table=self._table), (task_id, json.dumps(record), worker_id))
            if cur.fetchone() is not None:
                current=self._receipt(cur,task_id)
                if (current is None or current["record"]!=record or current["worker_id"]!=worker_id
                    or current["status"]!="running" or current["attempts"]!=1
                    or current["error_type"] is not None or current["completed_at"] is not None):
                    raise ValueError("Cleanup receipt identity changed during its claim transaction")
                return result("started",task_id)
            raise RuntimeError(f"Cleanup operation insert conflicted for task {task_id}")

    async def complete_observed_absence(self, task_id: str, lease: ExpiredResourceLease,
                                       observation: DockerResourceAbsenceObservation|BrowserCleanupCompletionObservation,
                                       *, namespace: str) -> None:
        if isinstance(observation,DockerResourceAbsenceObservation):
            if (lease.resource_type!="docker" or observation.container_id!=lease.external_resource_id
                or observation.allocation_id!=lease.allocation_id or observation.lease_namespace!=namespace):
                raise ValueError("Cleanup absence observation identity differs from its lease")
        elif isinstance(observation,BrowserCleanupCompletionObservation):
            if (lease.resource_type!="browser" or lease.browser_process is not None
                or observation.allocation_id!=lease.allocation_id or lease.external_resource_id!=lease.allocation_id
                or observation.lease_namespace!=namespace):
                raise ValueError("Browser completion observation identity differs from its allocation lease")
        else:
            raise ValueError("Unsupported cleanup completion observation")
        committed = await asyncio.to_thread(self._complete_observed_absence_sync, task_id, lease,
            observation.model_dump(mode="json"))
        LOGGER.info("resource_cleanup_absence_committed" if committed else "resource_cleanup_absence_superseded", extra={"task_id": task_id,
            "resource_id": lease.resource_id,"resource_type":lease.resource_type,
            "allocation_id": observation.allocation_id,"observer_worker_id": observation.observer_worker_id,
            "proof_scope":observation.scope})

    def _complete_observed_absence_sync(self, task_id, lease, observation) -> bool:
        record=_lease_record(lease)
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            row = self._receipt(cur,task_id,lock=True)
            if row is None or not _record_identity_matches(record, row["record"], namespace=observation["lease_namespace"]):
                raise ValueError(f"Cleanup receipt identity differs for task {task_id}")
            if row["status"] in {"completed", "skipped"}:
                return False
            if row["status"]=="failed":
                resolved=self._failure_resolution(cur,task_id,lease,observation["lease_namespace"],row,observation=observation)
                if resolved is None:
                    raise ValueError("Failed cleanup has no committed original-bound absence query")
                return True  # Preserve worker, attempt, error, timestamps and original failure.
            if row["status"] != "running":
                raise ValueError(f"Cleanup absence settlement requires a running receipt for task {task_id}")
            method="docker_absence_query"
            completion_query=None
            if observation.get("scope")=="browser_native_scope_closed_process_set_absent":
                completion_query=self._browser_scope_completion_query(
                    cur,task_id,lease,observation["lease_namespace"],row,observation,lock_allocation=True)
                if completion_query is None:
                    raise ValueError("Browser completion has no committed original-bound closed-scope query")
                method="browser_native_scope_absence"
            elif lease.resource_type!="docker":
                raise ValueError("Browser cleanup cannot complete from process absence alone")
            cur.execute(sql.SQL("""
                UPDATE {} SET status = 'completed', error_type = NULL, updated_at = NOW(), completed_at = NOW(),
                    record = jsonb_set(record, '{{absence_observation}}', %s::jsonb)
                WHERE task_id = %s AND status = 'running'
            """).format(self._table), (json.dumps(observation), task_id))
            if cur.rowcount != 1:
                raise RuntimeError(f"Cleanup absence settlement lost for task {task_id}")
            current=self._receipt(cur,task_id,validate_result=False)
            immutable={key:value for key,value in row["original"].items()
                if key not in {"status","error_type","updated_at","completed_at","record"}}
            if (current is None or any(current["original"].get(key)!=value for key,value in immutable.items())
                or current["status"]!="completed" or current["error_type"] is not None
                or current["record"].get("absence_observation")!=observation):
                raise ValueError("Cleanup completion receipt changed during settlement")
            if method=="browser_native_scope_absence":
                cur.execute(sql.SQL("SELECT * FROM {} WHERE query_id=%s").format(self._queries),(completion_query[0]["query_id"],))
                current_query=cur.fetchone()
                request,result=self._validate_query(current_query,lease,observation["lease_namespace"],row,cur)
                proof=self._browser_scope_completion_observation(
                    cur,lease,observation["lease_namespace"],request,result,current_query,lock_allocation=True)
                if (current_query!=completion_query[0] or proof is None
                    or proof.model_dump(mode="json")!=observation):
                    raise ValueError("Browser completion query or native closure changed during settlement")
            self._commit_result(cur,row,current,method=method)
        return True

    async def finish(self, task_id: str, *, worker_id: str, status: str,
                     error_type: str | None = None,lease: ExpiredResourceLease | None = None) -> None:
        if status not in {"completed", "skipped", "failed"}:
            raise ValueError(f"Unsupported cleanup status: {status}")
        await asyncio.to_thread(self._finish_sync, task_id, worker_id, status, error_type,lease)
        LOGGER.info("resource_cleanup_result_committed",extra={"task_id":task_id,"worker_id":worker_id,
            "status":status,"resource_id":lease.resource_id if lease is not None else None,"automatic_replay":False})

    def _finish_sync(self, task_id, worker_id, status, error_type,lease=None) -> None:
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            original=self._receipt(cur,task_id,lock=True)
            if original is None or original["worker_id"]!=worker_id or original["status"]!="running":
                raise RuntimeError(f"Cleanup receipt ownership lost for task {task_id}")
            if lease is not None and not _receipt_identity_matches(lease,original["record"]):
                raise ValueError("Cleanup receipt identity changed before result commit")
            cur.execute(sql.SQL("""
                UPDATE {} SET status = %s, error_type = %s, updated_at = NOW(),
                    completed_at = CASE WHEN %s IN ('completed', 'skipped') THEN NOW() ELSE NULL END
                WHERE task_id = %s AND worker_id = %s AND status = 'running'
            """).format(self._table), (status, error_type, status, task_id, worker_id))
            if cur.rowcount != 1:
                raise RuntimeError(f"Cleanup receipt ownership lost for task {task_id}")
            # The first UPDATE is provisional until its proof is in this same
            # transaction. All authoritative reads use _receipt's validation.
            current=self._receipt(cur,task_id,validate_result=False)
            mutable={"status","error_type","updated_at","completed_at"}
            if (current is None or any(current["original"].get(key)!=value
                for key,value in original["original"].items() if key not in mutable)
                or current["status"]!=status or current["error_type"]!=error_type
                or (current["completed_at"] is not None)!=(status in {"completed","skipped"})):
                raise ValueError("Cleanup receipt identity changed during its result transaction")
            self._commit_result(cur,original,current)

    def _commit_result(self,cur,original,current,*,method="adapter_return"):
        if current is None:
            raise ValueError("Cleanup result receipt is missing")
        proof=cleanup_result_commit(original["original"],current["original"],method=method)
        expected={**current["original"],"record":{**current["record"],"result_commit":proof}}
        cur.execute(sql.SQL("UPDATE {} SET record=jsonb_set(record,'{{result_commit}}',%s::jsonb) WHERE task_id=%s").format(
            self._table),(json.dumps(proof),original["task_id"]))
        final=self._receipt(cur,original["task_id"])
        if final is None or final["original"]!=expected:
            raise ValueError("Cleanup result receipt changed during its commit transaction")
        validate_cleanup_result_commit(final)
