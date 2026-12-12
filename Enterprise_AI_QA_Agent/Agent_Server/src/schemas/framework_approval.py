"""Application identities for the pinned native interrupt delivery protocol."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field
from src.schemas.session import ToolApprovalRequest
from src.schemas.tool_job import ToolJobRecord
from src.schemas.framework_harness_settings import FrameworkHarnessSettings
from src.schemas.operator_identity import OperatorPrincipal


def approval_value_hash(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False,
        separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


class FrameworkToolCallIdentity(BaseModel):
    """Stable source identity shared by interrupt projection and tool execution."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    checkpoint_namespace: str
    source_message_id: str = Field(min_length=1)
    tool_call_id: str = Field(min_length=1)
    tool_name: str = Field(min_length=1)
    arguments: dict[str, Any]


class NativeToolInterrupt(FrameworkToolCallIdentity):
    """Execution identity read from a pending native tool task, before projection."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    checkpoint_id: str = Field(min_length=1)
    graph_task_id: str = Field(min_length=1)
    task_path: str
    interrupt_id: str = Field(min_length=1)
    resume_index: int = Field(ge=0)
    format_version: Literal["langgraph-1.2.12"] = "langgraph-1.2.12"


class FrameworkInterruptLink(NativeToolInterrupt):
    model_config = ConfigDict(extra="forbid", frozen=True)

    approval_id: str = Field(min_length=1)
    binding_id: str = Field(min_length=1)
    tool_key: str = Field(min_length=1)
    tool_job_id: str = Field(min_length=1)
    scope_hash: str = Field(min_length=1)
    tool_schema_version: str = Field(min_length=1)
    business_call_id: str | None = Field(default=None, min_length=1)


def framework_tool_call_id(binding, native: FrameworkToolCallIdentity) -> str:
    return "framework:" + approval_value_hash([binding.binding_id, binding.turn_id,
        native.checkpoint_namespace, native.source_message_id, native.tool_call_id])


def framework_approval_id(binding, native: FrameworkToolCallIdentity) -> str:
    return str(uuid5(NAMESPACE_URL, "framework-approval:" + framework_tool_call_id(binding, native)))


class PreparedFrameworkApproval(BaseModel):
    """Unpublished business projection, committed only under a runtime owner."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    approval: ToolApprovalRequest
    job: ToolJobRecord
    link: FrameworkInterruptLink


class FrameworkDecisionReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    decision_id: str
    approval_id: str
    decision: dict[str, Any]
    decision_hash: str
    state: Literal["queued", "sending", "delivered"]
    created_at: datetime
    delivered_at: datetime | None = None
    applied_at: datetime | None = None
    proof: dict[str, Any] | None = None
    last_error: str | None = None


class FrameworkApprovalEffectObservation(BaseModel):
    """A read-only target observation linked to an unknown approval effect.

    This record preserves evidence provenance; it is never an application or
    ToolJob settlement receipt.
    """
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    observation_kind: Literal["target_readback"] = "target_readback"
    authoritative: Literal[False] = False
    decision_delivery_state: Literal["sending", "delivered"]
    binding_id: str = Field(min_length=1)
    approval_id: str = Field(min_length=1)
    decision_id: str = Field(min_length=1)
    origin_task_id: str = Field(min_length=1)
    reconciliation_task_id: str = Field(min_length=1)
    original_tool_job_id: str = Field(min_length=1)
    observer_tool_job_id: str = Field(min_length=1)
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    output_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_at: datetime


class FrameworkApprovalEffectObservationRequest(BaseModel):
    """Reference one already completed read-only ToolJob for an unknown effect."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    observer_tool_job_id: str = Field(min_length=1, max_length=160)


class FrameworkApprovalEffectAdjudicationRequest(FrameworkApprovalEffectObservationRequest):
    """Close a lost API response as failure after an explicit human readback review."""

    observation_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    effect_outcome: Literal["observed_applied", "observed_not_applied"]
    note: str = Field(min_length=1, max_length=2000, pattern=r"\S")


class FrameworkApprovalEffectAdjudication(FrameworkApprovalEffectAdjudicationRequest):
    schema_version: Literal[1] = 1
    scope: Literal["lost_response_failure_settlement"] = "lost_response_failure_settlement"
    id: str
    operator: OperatorPrincipal
    session_id: str
    turn_id: str
    binding_id: str
    approval_id: str
    decision_id: str
    origin_task_id: str
    predecessor_task_id: str
    reconciliation_task_id: str
    original_tool_job_id: str
    original_job_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    settled_output_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    tool_response_recovered: Literal[False] = False
    settled_tool_status: Literal["failed"] = "failed"
    adjudicated_at: datetime


class FrameworkContinuationPlan(PreparedFrameworkApproval):
    """One validated decision; invocation mode derives from durable delivery."""

    receipt: FrameworkDecisionReceipt
    harness_settings: FrameworkHarnessSettings | None = Field(default=None, exclude_if=lambda value: value is None)
    subagent_pause_version: Literal[1] | None = Field(default=None, exclude_if=lambda value: value is None)

    @property
    def continue_from_checkpoint(self) -> bool:
        return self.receipt.state == "delivered"

    @property
    def resume(self) -> dict[str, Any] | None:
        if self.continue_from_checkpoint:
            return None
        return {self.link.interrupt_id: dict(self.receipt.decision)}
