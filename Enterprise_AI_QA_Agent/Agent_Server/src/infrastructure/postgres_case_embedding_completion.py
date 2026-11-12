"""Validate original case facts and commit the existing job terminal atomically."""
import json
import logging

from src.application.test_cases.embedding_execution import CaseEmbeddingExecution
from src.application.test_cases.embedding_source import (case_embedding_is_superseded, CaseEmbeddingSourceMissing,
    require_case_embedding_source)
from src.infrastructure.postgres_case_embedding_application import PostgresCaseEmbeddingApplication
from src.infrastructure.postgres_test_case_embedding_store import TestCaseEmbeddingWrite
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.case_embedding_completion import CaseEmbeddingCompletionReceipt
from src.schemas.case_embedding_operation import CASE_EMBEDDING_SOURCE_FIELDS
from src.schemas.framework_approval import approval_value_hash
from src.schemas.case_embedding_settlement import embedding_execution_kind

LOGGER = logging.getLogger(__name__)


def _eligible(cur, row, worker_id, attempt, status):
    cur.execute("SELECT clock_timestamp() AS now")
    now = cur.fetchone()["now"]
    return (row is not None and row["worker_id"] == worker_id and row["attempts"] == attempt
        and embedding_execution_kind(row)=="embedding"
        and row["execution_protocol_version"] == 1 and row["lease_expires_at"] is not None
        and row["lease_expires_at"] > now and row["status"] in (
            {"persisted", "replicating"} if status == "completed" else {"claimed"}))


def _digest(value):
    return approval_value_hash(value) if value is not None else None


def require_completion_effects(cur,jobs,execution):
    """One source/proof rule for a live completion and an admitted settlement."""
    application=PostgresCaseEmbeddingApplication(jobs._settings)
    row=jobs._read_job(cur,execution.claim.task_id)
    operation=jobs._operation(row) if row is not None else None
    if operation is None or operation.status!="completed":
        raise ValueError("Case embedding completion has no original completed application response")
    record=TestCaseEmbeddingWrite.from_operation(operation)
    operation,proof=application.prepare(cur,record,execution)
    if proof is None:
        raise ValueError("Case embedding completion has no committed original application proof")
    row=jobs._read_job(cur,execution.claim.task_id)
    intent=jobs._completion_intent(row)
    if intent is None or operation.schema_version!=2:
        raise ValueError("Case embedding completion has no invocation-bound frozen scope")
    replica=jobs._replica(row,proof)
    if intent.replica_required and (replica is None or replica.status!="verified"):
        raise ValueError("Case embedding completion is missing its declared replica confirmation")
    return application,row,operation,record,proof,intent,replica


def complete_case_embedding_job(jobs, task_id, worker_id, attempt, status, version, dimension, redis_key):
    application = PostgresCaseEmbeddingApplication(jobs._settings)
    case = source_version = None
    source_fingerprint = None
    with postgres_connect(jobs._settings) as conn, conn.cursor() as cur:
        observed = jobs._read_job(cur, task_id)
        if not _eligible(cur, observed, worker_id, attempt, status):
            LOGGER.info("case_embedding_completion_not_eligible", extra={"task_id": task_id,
                "execution_attempt": attempt, "automatic_replay": False})
            return False
        claim = jobs._from_row(observed)
        if status == "completed":
            operation = claim.provider_operation
            if operation is None or operation.status != "completed":
                raise ValueError("Case embedding completion has no original completed application response")
            record = TestCaseEmbeddingWrite.from_operation(operation)
            application.read_source(cur, claim.case_id, claim.case_version_id, lock=True)
            row = jobs._lock_job(cur, task_id)
            if not _eligible(cur, row, worker_id, attempt, status):
                return False
            application,row,operation,record,proof,intent,replica=require_completion_effects(cur,jobs,CaseEmbeddingExecution(jobs,claim))
            expected_key = None
            if intent.replica_required:
                if row["status"] != "replicating" or replica is None or replica.status != "verified":
                    raise ValueError("Case embedding completion is missing its declared replica confirmation")
                expected_key = replica.target.redis_key
            elif row["status"] != "persisted":
                raise ValueError("Case embedding completion phase differs from its frozen scope")
            if (version, dimension, redis_key) != (record.embedding_version, record.embedding_dimension, expected_key):
                raise ValueError("Case embedding completion outcome differs from its original application")
            case, source_version = application.read_source(cur,claim.case_id,claim.case_version_id)
        else:
            # Normal and terminal projection consume the same supersedence rule.
            # Missing source is a no-send outcome, never a successful embedding.
            try:
                case, source_version = application.read_source(cur, claim.case_id, claim.case_version_id, lock=True)
            except CaseEmbeddingSourceMissing:
                pass
            if not case_embedding_is_superseded(case, source_version, case_id=claim.case_id,
                case_version_id=claim.case_version_id, content_hash=claim.content_hash):
                raise ValueError("Case embedding completion has no authoritative superseded source")
            row = jobs._lock_job(cur, task_id)
            if not _eligible(cur, row, worker_id, attempt, status):
                return False
            if any(row.get(k) is not None for k in ("provider_operation", "vector_application", "vector_replica")):
                raise ValueError("Superseded completion cannot discard original embedding effects")
            if any(v is not None for v in (version, dimension, redis_key)):
                raise ValueError("Superseded completion cannot carry a successful embedding outcome")
            intent = jobs._completion_intent(row)
            source_fingerprint = (_digest(case.model_dump(mode="json")) if case is not None else None,
                _digest(source_version.model_dump(mode="json")) if source_version is not None else None)
        cur.execute("SELECT clock_timestamp() AS now")
        now = cur.fetchone()["now"]
        receipt = CaseEmbeddingCompletionReceipt(schema_version=1, scope="case_embedding_original_job_completion_only",
            task_id=task_id, execution_attempt=attempt, worker_id=worker_id, status=status,
            source_sha256=approval_value_hash({k:row[k] for k in CASE_EMBEDDING_SOURCE_FIELDS}),
            intent_sha256=_digest(row.get("completion_intent")), operation_sha256=_digest(row.get("provider_operation")),
            application_sha256=_digest(row.get("vector_application")),
            replica_sha256=_digest(row.get("vector_replica")) if status == "completed" and intent.replica_required else None,
            case_sha256=_digest(case.model_dump(mode="json")) if case is not None else None,
            version_sha256=_digest(source_version.model_dump(mode="json")) if source_version is not None else None,
            embedding_version=version, embedding_dimension=dimension, redis_key=redis_key, recorded_at=now)
        cur.execute(f"""UPDATE {jobs._table} SET status=%s,embedding_version=%s,embedding_dimension=%s,redis_key=%s,
            worker_id=NULL,lease_expires_at=NULL,last_error_type=NULL,completed_at=%s,updated_at=%s,
            completion_receipt=%s::jsonb WHERE task_id=%s AND worker_id=%s AND attempts=%s
            AND status=%s AND execution_protocol_version=1 AND lease_expires_at>clock_timestamp()
            AND completion_intent IS NOT DISTINCT FROM %s::jsonb AND provider_operation IS NOT DISTINCT FROM %s::jsonb
            AND vector_application IS NOT DISTINCT FROM %s::jsonb AND vector_replica IS NOT DISTINCT FROM %s::jsonb""",
            (status,version,dimension,redis_key,now,now,receipt.model_dump_json(),task_id,worker_id,attempt,row["status"],
                *(json.dumps(row.get(k)) if row.get(k) is not None else None for k in (
                    "completion_intent", "provider_operation", "vector_application", "vector_replica"))))
        if cur.rowcount != 1:
            return False
        jobs._from_row(jobs._read_job(cur, task_id))
        if status == "completed":
            application.require_applied_row(cur, record, proof)
            current_case,current_version = application.read_source(cur,claim.case_id,claim.case_version_id)
            require_case_embedding_source(operation,current_case,current_version)
            application.require_active(current_case,current_version)
            application.require_request_source(current_case,current_version,operation.request)
        else:
            current_case = current_version = None
            try:
                current_case,current_version = application.read_source(cur,claim.case_id,claim.case_version_id)
            except CaseEmbeddingSourceMissing:
                pass
            current_fingerprint = (_digest(current_case.model_dump(mode="json")) if current_case is not None else None,
                _digest(current_version.model_dump(mode="json")) if current_version is not None else None)
            if current_fingerprint != source_fingerprint:
                raise ValueError("Superseded completion source changed during its terminal transaction")
    LOGGER.info("case_embedding_completion_recorded", extra={"task_id": task_id, "status": status,
        "execution_attempt": attempt, "automatic_replay": False})
    return True
