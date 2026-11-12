"""Validate original case/provider facts around the existing vector UPSERT."""
from __future__ import annotations

from dataclasses import asdict
import json

from src.application.test_cases.embedding_source import case_embedding_text, case_embedding_environment
from src.infrastructure.postgres_identifiers import postgres_relation_parts, postgres_relation_sql
from src.schemas.case_management import TestCaseRecord, TestCaseVersionRecord
from src.schemas.case_embedding_application import CaseEmbeddingApplication
from src.schemas.case_embedding_operation import CASE_EMBEDDING_SOURCE_FIELDS
from src.schemas.framework_approval import approval_value_hash


class PostgresCaseEmbeddingApplication:
    def __init__(self, settings):
        db = settings.database
        self.cases = postgres_relation_sql(postgres_relation_parts(db.postgres_test_case_table))
        self.versions = postgres_relation_sql(postgres_relation_parts(db.postgres_test_case_version_table))
        self.vectors = postgres_relation_sql(postgres_relation_parts(db.postgres_test_case_embedding_table))

    def prepare(self, cur, record, execution):
        # Match the existing activation lock order: case -> version -> job.
        # The case lock also serializes two jobs targeting the same case vector.
        cur.execute(f"SELECT * FROM {self.cases} WHERE id=%s FOR UPDATE", (record.case_id,))
        case_row = cur.fetchone()
        cur.execute(f"SELECT * FROM {self.versions} WHERE id=%s FOR SHARE", (record.case_version_id,))
        version_row = cur.fetchone()
        if case_row is None or version_row is None:
            raise ValueError("Case embedding application source is missing")
        case = TestCaseRecord.model_validate(case_row["record"])
        version = TestCaseVersionRecord.model_validate(version_row["record"])
        if (str(case_row["id"]), str(case_row["project_id"]), case_row["lifecycle_status"], str(case_row["active_version_id"])) != (
            case.id, case.project_id, case.lifecycle_status, str(case.active_version_id)) or (
            str(version_row["id"]), str(version_row["case_id"]), version_row["content_hash"]) != (
                version.id, version.case_id, version.content_hash):
            raise ValueError("Case embedding application source index differs from its original record")
        execution.require_source(case, version)
        if case.lifecycle_status != "active" or case.active_version_id != version.id:
            raise ValueError("Case embedding application source is no longer active")
        row = execution.jobs._lock_job(cur, execution.claim.task_id)
        self.require_owner(cur, row, execution.claim)
        operation = execution.jobs._operation(row)
        if operation is None or operation.status != "completed":
            raise ValueError("Case embedding application has no completed original response")
        if (case_embedding_text(case, version), case_embedding_environment(version.test_data), case.mode_key) != (
            operation.request.content, operation.request.environment, operation.request.mode_key):
            raise ValueError("Case embedding application source differs from its frozen request")
        if asdict(record) != asdict(type(record).from_operation(operation)):
            raise ValueError("Case embedding application differs from its original request and response")
        proof = execution.jobs._application(row, operation)
        if proof is not None:
            physical = self.physical_row(cur, record)
            if proof.vector_table != self.vectors or physical is None or approval_value_hash(physical) != proof.row_sha256:
                raise ValueError("Applied case embedding row differs from its original proof")
            self.require_owner(cur, row, execution.claim)
        return operation, proof

    @staticmethod
    def require_owner(cur, row, claim):
        cur.execute("SELECT clock_timestamp() AS now")
        now = cur.fetchone()["now"]
        if (row is None or row["worker_id"] != claim.worker_id or row["attempts"] != claim.attempts
            or row["execution_protocol_version"] != 1 or row["status"] not in {"embedding", "persisted", "replicating"}
            or row["lease_expires_at"] is None or row["lease_expires_at"] <= now
            or tuple(row[key] for key in CASE_EMBEDDING_SOURCE_FIELDS) != tuple(getattr(claim, key) for key in CASE_EMBEDDING_SOURCE_FIELDS)):
            raise RuntimeError("Case embedding application has no current original claim")

    def physical_row(self, cur, record):
        cur.execute(f"SELECT to_jsonb(original) AS record FROM {self.vectors} original WHERE case_version_id=%s AND embedding_version=%s",
            (record.case_version_id, record.embedding_version))
        row = cur.fetchone()
        return row["record"] if row is not None else None

    def record_applied(self, cur, record, execution, operation):
        physical = self.physical_row(cur, record)
        if physical is None:
            raise RuntimeError("Case embedding response has no applied physical vector row")
        expected = asdict(record)
        vector = expected.pop("embedding")
        expected.update(environment=record.environment or "any", mode_key=record.mode_key or "default")
        # PostgreSQL vector casts round to the stored representation. Compare
        # using that same cast, while validating every supplied scalar field.
        cur.execute(f"SELECT embedding=%s::vector AS matches FROM {self.vectors} WHERE case_version_id=%s AND embedding_version=%s",
            (json.dumps(vector), record.case_version_id, record.embedding_version))
        if not cur.fetchone()["matches"] or {key: physical.get(key) for key in expected} != expected:
            raise ValueError("Case embedding application postimage differs from its original response")
        cur.execute("SELECT clock_timestamp() AS now")
        proof = CaseEmbeddingApplication(schema_version=1, scope="case_embedding_application_only",
            operation_id=operation.operation_id, operation_sha256=approval_value_hash(operation.model_dump(mode="json")),
            vector_table=self.vectors, row_sha256=approval_value_hash(physical), applied_at=cur.fetchone()["now"])
        claim = execution.claim
        cur.execute(f"""UPDATE {execution.jobs._table} SET vector_application=%s::jsonb
            WHERE task_id=%s AND attempts=%s AND worker_id=%s AND execution_protocol_version=1
            AND status IN ('embedding','persisted','replicating') AND lease_expires_at>clock_timestamp()""",
            (proof.model_dump_json(), claim.task_id, claim.attempts, claim.worker_id))
        if cur.rowcount != 1:
            raise RuntimeError("Case embedding application claim expired before vector commit")
        return proof
