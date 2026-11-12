"""A job-scoped provider invocation consumes the original job's evidence ports."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
import logging

from src.application.context.embedding_runtime_service import EmbeddingBatchResult, EmbeddingConfigurationUnavailable, EmbeddingRuntimeService
from src.runtime.postgres_embedding_job_store import EmbeddingJob, PostgresEmbeddingJobStore
from src.schemas.case_embedding_operation import CaseEmbeddingRequest, CaseEmbeddingResponse
from src.application.test_cases.embedding_source import require_case_embedding_source

LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class CaseEmbeddingExecution:
    jobs: PostgresEmbeddingJobStore
    claim: EmbeddingJob

    def require_source(self, case, version):
        require_case_embedding_source(self.claim, case, version)

    async def embed(self, runtime: EmbeddingRuntimeService, content, *, environment, mode_key, replica_required=False):
        await self.jobs.prepare_completion_intent(self.claim, replica_required=replica_required)
        config = (await runtime.resolve_configuration()).model_copy(deep=True)
        request = CaseEmbeddingRequest.build(content, environment=environment, mode_key=mode_key, config=config)
        operation = await self.jobs.prepare_provider_operation(self.claim, request)
        try:
            result = await runtime.embed_texts([content], config=config, use_cache=request.use_cache)
            response = CaseEmbeddingResponse.from_result(result)
            outcome = operation.model_copy(update={"status": "completed", "response": response,
                "completed_at": datetime.now(timezone.utc)})
            # Validate cross-model identity before saving, not after the SQL writer.
            type(outcome).model_validate_json(outcome.model_dump_json())
        except (Exception, asyncio.CancelledError) as exc:
            outcome = operation.model_copy(update={"status": "unavailable" if isinstance(exc, EmbeddingConfigurationUnavailable)
                else "unknown", "completed_at": datetime.now(timezone.utc), "error_type": type(exc).__name__})
            try:
                await self.jobs.record_provider_outcome(outcome)
            except Exception as record_error:
                LOGGER.warning("case_embedding_provider_outcome_unconfirmed", extra={
                    "task_id": operation.task_id, "operation_id": operation.operation_id,
                    "error_type": type(record_error).__name__, "automatic_replay": False})
            raise
        # Do not classify a response persistence/ACK failure as a provider error.
        # An invoking original may still have committed its completed observation.
        await self.jobs.record_provider_outcome(outcome)
        return EmbeddingBatchResult(**response.model_dump())
