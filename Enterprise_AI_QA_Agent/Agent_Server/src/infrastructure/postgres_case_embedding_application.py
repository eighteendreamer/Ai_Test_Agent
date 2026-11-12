"""Validate original case/provider facts around the existing vector UPSERT."""
from __future__ import annotations

from dataclasses import asdict
import json
import logging

from src.application.test_cases.embedding_source import (case_embedding_text, case_embedding_environment,
    require_case_embedding_source, CaseEmbeddingSourceChanged, CaseEmbeddingSourceMissing, CaseEmbeddingSourceInactive)
from src.infrastructure.postgres_identifiers import postgres_relation_parts, postgres_relation_sql
from src.schemas.case_management import TestCaseRecord, TestCaseVersionRecord
from src.schemas.case_embedding_application import CaseEmbeddingApplication, CaseEmbeddingReconciliation
from src.schemas.case_embedding_operation import CASE_EMBEDDING_SOURCE_FIELDS
from src.schemas.framework_approval import approval_value_hash
from src.infrastructure.postgres_memory_evidence import evidence_table_exists
from src.application.test_cases.embedding_saved_response import SavedCaseEmbeddingApplication
from src.schemas.case_embedding_completion import CaseEmbeddingCompletionDependencyDrift

LOGGER=logging.getLogger(__name__)


class CaseEmbeddingApplicationDrift(ValueError):
    def __init__(self, reason_code, *, message="Applied case embedding row differs from its original proof"):
        self.reason_code = reason_code
        super().__init__(message)


class PostgresCaseEmbeddingApplication:
    def __init__(self, settings):
        db = settings.database
        self.cases = postgres_relation_sql(postgres_relation_parts(db.postgres_test_case_table))
        self.versions = postgres_relation_sql(postgres_relation_parts(db.postgres_test_case_version_table))
        self.vectors = postgres_relation_sql(postgres_relation_parts(db.postgres_test_case_embedding_table))

    def prepare(self, cur, record, execution):
        # Match the existing activation lock order: case -> version -> job.
        # The case lock also serializes two jobs targeting the same case vector.
        case, version = self.read_source(cur, record.case_id, record.case_version_id, lock=True)
        execution.require_source(case, version)
        self.require_active(case, version)
        row = execution.jobs._lock_job(cur, execution.claim.task_id)
        self.require_authority(cur, row, execution)
        operation = execution.jobs._operation(row)
        if operation is None or operation.status != "completed":
            raise ValueError("Case embedding application has no completed original response")
        if operation.execution_attempt != execution.claim.attempts:
            raise ValueError("Case embedding application differs from its original invocation attempt")
        self.require_request_source(case, version, operation.request)
        if asdict(record) != asdict(type(record).from_operation(operation)):
            raise ValueError("Case embedding application differs from its original request and response")
        proof = execution.jobs._application(row, operation)
        if proof is not None:
            self.require_applied_row(cur, record, proof)
            self.require_authority(cur, row, execution)
        elif isinstance(execution, SavedCaseEmbeddingApplication) and self.physical_row(cur, record) is not None:
            raise ValueError("Saved case embedding response cannot adopt a vector without its application proof")
        return operation, proof

    def read_source(self, cur, case_id, version_id, *, lock=False):
        cur.execute(f"SELECT * FROM {self.cases} WHERE id=%s" + (" FOR UPDATE" if lock else ""), (case_id,))
        case_row = cur.fetchone()
        cur.execute(f"SELECT * FROM {self.versions} WHERE id=%s" + (" FOR SHARE" if lock else ""), (version_id,))
        version_row = cur.fetchone()
        if case_row is None or version_row is None:
            raise CaseEmbeddingSourceMissing("Case embedding application source is missing")
        case = TestCaseRecord.model_validate(case_row["record"])
        version = TestCaseVersionRecord.model_validate(version_row["record"])
        if (str(case_row["id"]), str(case_row["project_id"]), case_row["lifecycle_status"], str(case_row["active_version_id"])) != (
            case.id, case.project_id, case.lifecycle_status, str(case.active_version_id)) or (
            str(version_row["id"]), str(version_row["case_id"]), version_row["content_hash"]) != (
                version.id, version.case_id, version.content_hash):
            raise CaseEmbeddingSourceChanged("Case embedding application source index differs from its original record")
        return case, version

    @staticmethod
    def require_active(case, version):
        if case.lifecycle_status != "active" or case.active_version_id != version.id:
            raise CaseEmbeddingSourceInactive("Case embedding application source is no longer active")

    @staticmethod
    def require_request_source(case, version, request):
        if (case_embedding_text(case, version), case_embedding_environment(version.test_data), case.mode_key) != (
            request.content, request.environment, request.mode_key):
            raise CaseEmbeddingSourceChanged("Case embedding application source differs from its frozen request")

    def require_applied_row(self, cur, record, proof):
        if proof.vector_table != self.vectors:
            raise CaseEmbeddingApplicationDrift("application_target_changed")
        physical = self.physical_row(cur, record)
        if physical is None:
            raise CaseEmbeddingApplicationDrift("applied_row_missing")
        if approval_value_hash(physical) != proof.row_sha256:
            raise CaseEmbeddingApplicationDrift("applied_row_changed")
        self.require_postimage(cur, record, physical)

    def reconcile(self, cur, task_id, jobs, record_type):
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SELECT transaction_timestamp() AS observed_at, pg_current_snapshot()::text AS snapshot_id")
        observation = cur.fetchone()
        stores = {"job_store_present": evidence_table_exists(cur, jobs._table),
            "case_store_present": evidence_table_exists(cur, self.cases),
            "version_store_present": evidence_table_exists(cur, self.versions),
            "vector_store_present": evidence_table_exists(cur, self.vectors)}
        values = dict(**observation, **stores, task_id=task_id)
        if not stores["job_store_present"]:
            return CaseEmbeddingReconciliation(**values, status="not_recorded", reason_code="job_store_missing")
        row = jobs._read_job(cur, task_id)
        if row is None:
            return CaseEmbeddingReconciliation(**values, status="not_recorded", reason_code="job_not_recorded")
        values.update(job_recorded=True, job_status=row["status"], project_id=row["project_id"],
            case_id=row["case_id"], case_version_id=row["case_version_id"])
        kind,admission,settlement=jobs._settlement_state(row)
        values["execution_kind"]=kind
        if kind=="settlement_only":
            return CaseEmbeddingReconciliation(**values,origin_task_id=admission.origin_task_id,
                settlement_admission_recorded=True,settlement_recorded=settlement is not None,
                status="settled" if settlement is not None else "settlement_pending",
                reason_code="settlement_receipt_recorded" if settlement is not None else "settlement_admitted")
        operation = jobs._operation(row)
        proof = jobs._application(row, operation)
        replica = jobs._replica(row, proof)
        completion_intent = jobs._completion_intent(row)
        completion_issue=None
        try:
            completion = jobs._completion_receipt(row)
        except CaseEmbeddingCompletionDependencyDrift as exc:
            completion=None
            completion_issue=exc
        values.update(completion_intent_recorded=completion_intent is not None,
            completion_replica_required=completion_intent.replica_required if completion_intent is not None else None,
            completion_recorded=row.get("completion_receipt") is not None,
            completion_status=completion.status if completion is not None else None,
            completion_evidence_status="verified" if completion is not None else "not_recorded")
        if replica is not None:
            values.update(replica_recorded=True, replica_status=replica.status,
                replica_operation_id=replica.replica_operation_id)
        if operation is None:
            return CaseEmbeddingReconciliation(**values, status="not_recorded", reason_code="provider_not_recorded")
        values.update(provider_recorded=True, operation_id=operation.operation_id, provider_status=operation.status,
            response_recorded=operation.response is not None, application_recorded=proof is not None)
        source_issue = None
        if not stores["case_store_present"] or not stores["version_store_present"]:
            values["source_status"] = "missing"
            source_issue = ("drifted", "source_store_missing")
        else:
            try:
                case, version = self.read_source(cur, operation.case_id, operation.case_version_id)
                require_case_embedding_source(operation, case, version)
                self.require_request_source(case, version, operation.request)
                self.require_active(case, version)
            except CaseEmbeddingSourceMissing:
                values["source_status"] = "missing"
                source_issue = ("drifted", "source_missing")
            except CaseEmbeddingSourceInactive:
                values["source_status"] = "superseded"
                source_issue = ("superseded", "source_no_longer_active")
            except CaseEmbeddingSourceChanged:
                values["source_status"] = "drifted"
                source_issue = ("drifted", "source_changed")
            else:
                values["source_status"] = "verified"
        physical_issue = None
        if operation.response is None:
            status, reason = ("unavailable", "embedding_configuration_unavailable") if operation.status == "unavailable" else (
                "unknown", "provider_effect_unknown")
        else:
            record = record_type.from_operation(operation)
            physical = self.physical_row(cur, record) if stores["vector_store_present"] else None
            values["physical_row_present"] = physical is not None
            if proof is None:
                status, reason = ("unproven", "vector_without_application_proof") if physical is not None else (
                    "response_saved", "provider_response_recorded")
            elif not stores["vector_store_present"]:
                physical_issue = ("drifted", "vector_store_missing")
            else:
                try:
                    self.require_applied_row(cur, record, proof)
                except CaseEmbeddingApplicationDrift as exc:
                    physical_issue = ("drifted", exc.reason_code)
                else:
                    values["physical_row_verified"] = True
                    status, reason = "applied", "application_verified"
        status, reason = physical_issue or source_issue or (status, reason)
        if completion_issue is not None:
            if physical_issue is None and proof is not None:
                raise completion_issue
            values["completion_evidence_status"]="unproven_application"
            LOGGER.warning("case_embedding_completion_application_unproven",extra={"task_id":task_id,
                "recovery_reason":reason,"automatic_replay":False})
        return CaseEmbeddingReconciliation(**values, status=status, reason_code=reason)

    @staticmethod
    def require_owner(cur, row, claim):
        cur.execute("SELECT clock_timestamp() AS now")
        now = cur.fetchone()["now"]
        if (row is None or row["worker_id"] != claim.worker_id or row["attempts"] != claim.attempts
            or row["execution_protocol_version"] != 1 or row["status"] not in {"embedding", "persisted", "replicating"}
            or row["lease_expires_at"] is None or row["lease_expires_at"] <= now
            or tuple(row[key] for key in CASE_EMBEDDING_SOURCE_FIELDS) != tuple(getattr(claim, key) for key in CASE_EMBEDDING_SOURCE_FIELDS)):
            raise RuntimeError("Case embedding application has no current original claim")

    def require_authority(self, cur, row, execution):
        if isinstance(execution, SavedCaseEmbeddingApplication):
            self.require_saved_response(cur, row, execution)
            return
        self.require_owner(cur, row, execution.claim)

    @staticmethod
    def commit_permission(execution):
        if isinstance(execution, SavedCaseEmbeddingApplication):
            return ("status=%s AND recovery_phase IS NOT DISTINCT FROM %s AND "
                "(lease_expires_at IS NULL OR lease_expires_at<=clock_timestamp())",
                (execution.claim.status, execution.claim.recovery_phase))
        return "status IN ('embedding','persisted','replicating') AND lease_expires_at>clock_timestamp()", ()

    @staticmethod
    def require_saved_response(cur, row, execution):
        cur.execute("SELECT clock_timestamp() AS now")
        now = cur.fetchone()["now"]
        claim = execution.claim
        if (row is None or row["execution_protocol_version"] != 1 or row["attempts"] != claim.attempts
            or tuple(row[key] for key in CASE_EMBEDDING_SOURCE_FIELDS) != tuple(getattr(claim, key) for key in CASE_EMBEDDING_SOURCE_FIELDS)
            or row["status"] != claim.status or row["worker_id"] != claim.worker_id
            or row.get("recovery_phase") != claim.recovery_phase
            or row["lease_expires_at"] is not None and row["lease_expires_at"] > now):
            raise RuntimeError("Saved case embedding application has an active or changed original owner")
        operation = execution.jobs._operation(row)
        if operation is None or operation.status != "completed" or operation != claim.provider_operation:
            raise ValueError("Saved case embedding application requires its exact original completed response")
        # A terminated job may only verify its existing application. Interrupted
        # effect phases may install the response without resetting the job.
        allowed = (row["status"] in {"embedding", "persisted", "replicating"}
            or row["status"] == "recovery_required" and row.get("recovery_phase") in {"embedding", "persisted", "replicating"}
            or row["status"] == "completed" and row.get("vector_application") is not None)
        if not allowed:
            raise RuntimeError("Saved case embedding job has no interrupted application authority")

    def physical_row(self, cur, record):
        cur.execute(f"SELECT to_jsonb(original) AS record FROM {self.vectors} original WHERE case_version_id=%s AND embedding_version=%s",
            (record.case_version_id, record.embedding_version))
        row = cur.fetchone()
        return row["record"] if row is not None else None

    def require_postimage(self, cur, record, physical):
        expected = asdict(record)
        vector = expected.pop("embedding")
        expected.update(environment=record.environment or "any", mode_key=record.mode_key or "default")
        # PostgreSQL vector casts round to the stored representation. Compare
        # using that same cast, while validating every supplied scalar field.
        cur.execute(f"SELECT embedding=%s::vector AS matches FROM {self.vectors} WHERE case_version_id=%s AND embedding_version=%s",
            (json.dumps(vector), record.case_version_id, record.embedding_version))
        if not cur.fetchone()["matches"] or {key: physical.get(key) for key in expected} != expected:
            raise CaseEmbeddingApplicationDrift("applied_row_mismatches_response",
                message="Case embedding application postimage differs from its original response")

    def record_applied(self, cur, record, execution, operation):
        physical = self.physical_row(cur, record)
        if physical is None:
            raise RuntimeError("Case embedding response has no applied physical vector row")
        self.require_postimage(cur, record, physical)
        cur.execute("SELECT clock_timestamp() AS now")
        proof = CaseEmbeddingApplication(schema_version=1, scope="case_embedding_application_only",
            operation_id=operation.operation_id, operation_sha256=approval_value_hash(operation.model_dump(mode="json")),
            vector_table=self.vectors, row_sha256=approval_value_hash(physical), applied_at=cur.fetchone()["now"])
        claim = execution.claim
        permission, permission_values = self.commit_permission(execution)
        cur.execute(f"""UPDATE {execution.jobs._table} SET vector_application=%s::jsonb
            WHERE task_id=%s AND attempts=%s AND worker_id IS NOT DISTINCT FROM %s AND execution_protocol_version=1
            AND provider_operation=%s::jsonb AND {permission}""",
            (proof.model_dump_json(), claim.task_id, claim.attempts, claim.worker_id, operation.model_dump_json(), *permission_values))
        if cur.rowcount != 1:
            raise RuntimeError("Case embedding application claim expired before vector commit")
        return proof
