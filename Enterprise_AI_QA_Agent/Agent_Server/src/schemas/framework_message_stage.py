"""Initial-message admission and immutable pre-graph execution facts."""
from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from src.schemas.framework_graph_input import FrameworkPauseResumeIntent
from src.schemas.runtime_binding import RuntimeCheckpointSource


class FrameworkSubmissionSource(BaseModel):
    """Session input immediately before and after the server's owned submission."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    before_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    after_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class FrameworkMessageRecoveryLink(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    predecessor_task_id: str = Field(min_length=1)
    predecessor_attempt_id: str = Field(min_length=1)
    predecessor_owner_epoch: int = Field(ge=1)
    budget_sha256: str = Field(min_length=1)
    admitted_at: datetime
    resume_phase: Literal["submitted", "orchestrating", "orchestrated", "runtime_submitted", "finalizing", "settling", "settlement_only", "pause_finalizing", "native_continuing"] = "submitted"
    source_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    execution_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    model_calls_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    result_reference: str | None = Field(default=None, min_length=1)
    result_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    pending_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    pending_sha256_version: Literal[2, 3, 4, 5, 6, 7, 8] | None = None
    native_pending_proof: dict[str, Any] | None = None
    native_event_references: list[dict[str, Any]] | None = None
    pending_source: RuntimeCheckpointSource | None = None
    pending_summary_attempt_id: str | None = Field(default=None, min_length=1)
    pause_request_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def require_summary_reservation_proof(self):
        if self.pending_summary_attempt_id is not None and (
            self.resume_phase != "native_continuing" or self.pending_sha256_version not in {5, 6}
        ):
            raise ValueError("A selected summary reservation requires a native ready proof")
        return self

    @model_serializer(mode="wrap")
    def preserve_legacy_pending_digest(self, handler):
        value = handler(self)
        if self.pending_sha256_version is None:
            value.pop("pending_sha256_version", None)
        if self.native_event_references is None:
            value.pop("native_event_references", None)
        if self.pending_source is None:
            value.pop("pending_source", None)
        if self.pending_summary_attempt_id is None:
            value.pop("pending_summary_attempt_id", None)
        if self.pause_request_sha256 is None:
            value.pop("pause_request_sha256", None)
        return value


class FrameworkApprovalFinalizationLink(FrameworkMessageRecoveryLink):
    resume_phase: Literal["finalizing"] = "finalizing"
    owner_attempt_id: str | None = Field(default=None, min_length=1)
    owner_epoch: int | None = Field(default=None, ge=1)


class FrameworkApprovalFinalizationProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[2] = 2
    scope: Literal["application_finalization"] = "application_finalization"
    origin_task_id: str = Field(min_length=1)
    origin_attempt_id: str = Field(min_length=1)
    decision_id: str = Field(min_length=1)
    finalization: FrameworkMessageRecoveryLink


class FrameworkApprovalSettlementLink(FrameworkApprovalFinalizationLink):
    resume_phase: Literal["settling"] = "settling"


class FrameworkPauseResumeLink(BaseModel):
    """One claimed owner continuing the original native pause checkpoint."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    predecessor_task_id: str = Field(min_length=1)
    owner_attempt_id: str = Field(min_length=1)
    owner_epoch: int = Field(ge=1)
    intent: FrameworkPauseResumeIntent


class FrameworkApprovalSettlementProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[3] = 3
    scope: Literal["application_settlement"] = "application_settlement"
    origin_task_id: str = Field(min_length=1)
    origin_attempt_id: str = Field(min_length=1)
    decision_id: str = Field(min_length=1)
    settlement: FrameworkMessageRecoveryLink


class FrameworkApprovalPausedSettlementIntent(FrameworkMessageRecoveryLink):
    resume_phase: Literal["pause_settling"] = "pause_settling"


class FrameworkApprovalPausedSettlementLink(FrameworkApprovalPausedSettlementIntent):
    owner_attempt_id: str | None = Field(default=None, min_length=1)
    owner_epoch: int | None = Field(default=None, ge=1)


class FrameworkApprovalPausedSettlementProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[4] = 4
    scope: Literal["paused_application_settlement"] = "paused_application_settlement"
    origin_task_id: str = Field(min_length=1)
    origin_attempt_id: str = Field(min_length=1)
    decision_id: str = Field(min_length=1)
    settlement: FrameworkApprovalPausedSettlementIntent


class FrameworkApprovalPausedFinalizationIntent(FrameworkMessageRecoveryLink):
    resume_phase: Literal["pause_finalizing"] = "pause_finalizing"


class FrameworkApprovalPausedFinalizationLink(FrameworkApprovalPausedFinalizationIntent):
    owner_attempt_id: str | None = Field(default=None, min_length=1)
    owner_epoch: int | None = Field(default=None, ge=1)


class FrameworkApprovalPausedFinalizationProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[5] = 5
    scope: Literal["paused_application_finalization"] = "paused_application_finalization"
    origin_task_id: str = Field(min_length=1)
    origin_attempt_id: str = Field(min_length=1)
    decision_id: str = Field(min_length=1)
    finalization: FrameworkApprovalPausedFinalizationIntent


class FrameworkPausedInvocationArchive(BaseModel):
    """Historical application material; never a live projection/execution grant."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    scope: Literal["paused_invocation_history"] = "paused_invocation_history"
    resumed_by_task_id: str = Field(min_length=1)
    original_stage: dict[str, Any]
    original_stage_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class FrameworkMessageStage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66] = 3
    task_id: str
    binding_id: str
    input_sha256: str
    user_message_id: str
    phase: Literal["submitted", "orchestrating", "orchestrated", "runtime_submitted", "projected"]
    owner_epoch: int | None = None
    owner_attempt_id: str | None = None
    source_manifest: dict[str, Any] | None = None
    source_sha256: str | None = None
    execution_request: dict[str, Any] | None = None
    execution_sha256: str | None = None
    result_reference: str | None = None
    recoveries: list[FrameworkMessageRecoveryLink] = Field(default_factory=list)
    approval_finalizations: list[FrameworkApprovalFinalizationLink] = Field(default_factory=list)
    approval_settlements: list[FrameworkApprovalSettlementLink] = Field(default_factory=list)
    approval_paused_settlements: list[FrameworkApprovalPausedSettlementLink] = Field(default_factory=list)
    approval_paused_finalizations: list[FrameworkApprovalPausedFinalizationLink] = Field(default_factory=list)
    pause_resumes: list[FrameworkPauseResumeLink] = Field(default_factory=list)
    paused_invocations: dict[str, FrameworkPausedInvocationArchive] = Field(default_factory=dict)
    created_at: datetime
    updated_at: datetime

    @model_serializer(mode="wrap")
    def preserve_legacy_facts(self, handler):
        value = handler(self)
        if self.schema_version < 18 and not self.approval_finalizations:
            value.pop("approval_finalizations", None)
        if self.schema_version < 23 and not self.approval_settlements:
            value.pop("approval_settlements", None)
        if self.schema_version < 33 and not self.pause_resumes:
            value.pop("pause_resumes", None)
        if self.schema_version < 43 and not self.approval_paused_settlements:
            value.pop("approval_paused_settlements", None)
        if self.schema_version < 44 and not self.approval_paused_finalizations:
            value.pop("approval_paused_finalizations", None)
        if self.schema_version < 45 and not self.paused_invocations:
            value.pop("paused_invocations", None)
        return value

    @property
    def current_task_id(self):
        return self.recoveries[-1].task_id if self.recoveries else self.task_id
