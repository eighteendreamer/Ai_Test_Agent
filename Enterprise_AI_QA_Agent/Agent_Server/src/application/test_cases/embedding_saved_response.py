"""A maintenance application carries original evidence, never invocation rights."""
from dataclasses import dataclass

from src.application.test_cases.embedding_source import require_case_embedding_source
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from src.schemas.case_embedding_operation import CaseEmbeddingOperation, CASE_EMBEDDING_SOURCE_FIELDS


@dataclass(frozen=True)
class SavedCaseEmbeddingClaim:
    """Application-only original facts; it carries no completion or invocation authority."""
    task_id: str
    source_type: str
    source_id: str
    source_version: str
    project_id: str
    case_id: str
    case_version_id: str
    content_hash: str
    status: str
    attempts: int
    worker_id: str | None
    recovery_phase: str | None
    provider_operation: CaseEmbeddingOperation


@dataclass(frozen=True)
class SavedCaseEmbeddingApplication:
    jobs: PostgresEmbeddingJobStore
    claim: SavedCaseEmbeddingClaim

    @classmethod
    def from_row(cls, jobs, row):
        operation=jobs._operation(row) if row is not None else None
        if operation is None or operation.status!="completed":
            raise ValueError("Saved case embedding response is not recorded or completed")
        proof=jobs._application(row,operation)
        jobs._replica(row,proof)
        claim=SavedCaseEmbeddingClaim(**{key:row[key] for key in CASE_EMBEDDING_SOURCE_FIELDS},
            status=row["status"],attempts=row["attempts"],worker_id=row["worker_id"],
            recovery_phase=row.get("recovery_phase"),provider_operation=operation)
        return cls(jobs,claim)

    def require_source(self, case, version):
        require_case_embedding_source(self.claim, case, version)
