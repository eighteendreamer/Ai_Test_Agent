"""Public approval progress; contains no execution authority or resume payload."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.tool_job import ToolJobStatus


class FrameworkApprovalEffectObservationProgress(BaseModel):
    """Minimal, non-authoritative target-readback summary for operators."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    observer_tool_job_id: str = Field(min_length=1)
    observation_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_at: datetime
    authoritative: Literal[False] = False


class FrameworkApprovalEffectAdjudicationProgress(BaseModel):
    """Audit summary, never a Runner response or a formal test verdict."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str
    effect_outcome: Literal["observed_applied", "observed_not_applied"]
    adjudicated_at: datetime
    operator_credential_id: str
    settled_tool_status: Literal["failed"] = "failed"
    tool_response_recovered: Literal[False] = False


class FrameworkApprovalProgress(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    approval_id: str
    turn_id: str
    tool_job_id: str | None = None
    tool_key: str
    tool_name: str
    decision: Literal["pending", "approved", "denied"]
    phase: Literal["awaiting_decision", "decision_submitted", "executing", "applying_result", "applied", "recovery_required"]
    observed_at: datetime
    delivery_state: Literal["queued", "sending", "delivered"] | None = None
    tool_status: ToolJobStatus | None = None
    task_status: str | None = None
    outcome: Literal["rejected", "governance_denied", "tool_result"] | None = None
    decided_at: datetime | None = None
    delivered_at: datetime | None = None
    applied_at: datetime | None = None
    effect_observations: list[FrameworkApprovalEffectObservationProgress] = Field(default_factory=list)
    effect_adjudication: FrameworkApprovalEffectAdjudicationProgress | None = None
