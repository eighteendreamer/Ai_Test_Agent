"""A maintenance application carries original evidence, never invocation rights."""
from dataclasses import dataclass

from src.application.test_cases.embedding_source import require_case_embedding_source
from src.runtime.postgres_embedding_job_store import EmbeddingJob, PostgresEmbeddingJobStore


@dataclass(frozen=True)
class SavedCaseEmbeddingApplication:
    jobs: PostgresEmbeddingJobStore
    claim: EmbeddingJob

    def require_source(self, case, version):
        require_case_embedding_source(self.claim, case, version)
