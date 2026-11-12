"""A committed physical vector row, bound to its original provider evidence."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class CaseEmbeddingApplication(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    scope: Literal["case_embedding_application_only"]
    operation_id: str
    operation_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    vector_table: str
    row_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    applied_at: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Case embedding application requires an integer version")
        return value


class CaseEmbeddingReconciliation(BaseModel):
    """Observation of original facts; no invocation, apply or retry authority."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["case_embedding_observation_only"] = "case_embedding_observation_only"
    task_id: str
    observed_at: datetime
    snapshot_id: str
    job_store_present: bool
    case_store_present: bool
    version_store_present: bool
    vector_store_present: bool
    job_recorded: bool = False
    execution_kind:Literal["embedding","settlement_only"]="embedding"
    origin_task_id:str|None=None
    settlement_admission_recorded:bool=False
    settlement_recorded:bool=False
    job_status: Literal["queued", "claimed", "embedding", "persisted", "replicating", "retryable",
        "failed", "recovery_required", "completed", "superseded"] | None = None
    project_id: str | None = None
    case_id: str | None = None
    case_version_id: str | None = None
    provider_recorded: bool = False
    operation_id: str | None = None
    provider_status: Literal["invoking", "completed", "unknown", "unavailable"] | None = None
    response_recorded: bool = False
    application_recorded: bool = False
    completion_intent_recorded: bool = False
    completion_replica_required: bool | None = None
    completion_recorded: bool = False
    completion_status: Literal["completed", "superseded"] | None = None
    completion_evidence_status: Literal["not_recorded","verified","unproven_application"] = "not_recorded"
    replica_recorded: bool = False
    replica_status: Literal["intent_recorded", "verified"] | None = None
    replica_operation_id: str | None = None
    replica_target_checked: Literal[False] = False
    physical_row_present: bool | None = None
    physical_row_verified: bool = False
    source_status: Literal["not_checked", "missing", "verified", "drifted", "superseded"] = "not_checked"
    status: Literal["not_recorded", "unknown", "unavailable", "response_saved", "applied", "unproven", "drifted", "superseded","settled","settlement_pending"]
    reason_code: Literal["job_store_missing", "job_not_recorded", "provider_not_recorded", "provider_effect_unknown",
        "embedding_configuration_unavailable", "provider_response_recorded", "application_verified", "vector_without_application_proof",
        "source_store_missing", "source_missing", "source_changed", "source_no_longer_active", "vector_store_missing",
        "application_target_changed", "applied_row_missing", "applied_row_changed", "applied_row_mismatches_response",
        "settlement_receipt_recorded","settlement_admitted"]
    automatic_replay_allowed: Literal[False] = False
