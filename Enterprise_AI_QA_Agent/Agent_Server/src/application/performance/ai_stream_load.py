"""Frozen finite SDK workload; data alone never grants execution permission."""
from dataclasses import dataclass
import hashlib
import json
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from src.schemas.model_config import ModelInvocationParameters, ModelInvocationRequest, ModelTransportOptions
from .engine_adapter import RawMetrics
from .ai_stream_sla import AIStreamSLA


class AIStreamLoadStage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    concurrency: StrictInt = Field(ge=1)
    requests: StrictInt = Field(ge=1)
    duration_seconds: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False,
        exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_capacity(self):
        if self.requests < self.concurrency:
            raise ValueError("AI stream stage requires at least one request per concurrency slot")
        return self


class AIStreamLoadPlan(BaseModel):
    """JSON strings detach mutable request/runtime dictionaries from callers.

    Counterparts: generation_pipeline.invoke_frozen and the original governed
    DTO contract. Root policy still checks owner, configuration, deadline,
    budget and each durable logical position before every physical send.
    """
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    workload_id: UUID = Field(default_factory=uuid4)
    parameters: ModelInvocationParameters
    runtime_parameters_json: str
    request_json: str
    transport_options: ModelTransportOptions
    stages: tuple[AIStreamLoadStage, ...] = Field(min_length=1)
    sla: AIStreamSLA | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_workload(self):
        if self.transport_options.max_retries != 0:
            raise ValueError("AI stream load requires zero hidden retries")
        if not self.parameters.capabilities.streaming:
            raise ValueError("AI stream load requires streaming capability")
        if not isinstance(json.loads(self.runtime_parameters_json), dict):
            raise ValueError("AI stream load requires a frozen runtime projection")
        request = ModelInvocationRequest.model_validate_json(self.request_json)
        if request.tools:
            raise ValueError("AI stream load cannot dispatch tools")
        previous = 0
        for stage in self.stages:
            if (previous == 0 and stage.concurrency != 1) or stage.concurrency <= previous:
                raise ValueError("AI stream load must start at one and increase stage concurrency")
            previous = stage.concurrency
        return self

    @classmethod
    def freeze(cls, *, model_runtime, model_key, request, stages, sla=None):
        configuration = model_runtime.get_model_config(model_key)
        if configuration is None:
            raise ValueError("AI stream load requires an available model configuration")
        options = model_runtime.governed_transport_options()
        return cls(parameters=ModelInvocationParameters.from_configuration(configuration),
            runtime_parameters_json=json.dumps(model_runtime.get_invocation_runtime_parameters(
                model_key, transport_options=options), sort_keys=True, allow_nan=False),
            request_json=request.model_dump_json(), transport_options=options, stages=stages, sla=sla)

    @property
    def fingerprint(self):
        return hashlib.sha256(json.dumps(self.model_dump(mode="json"), sort_keys=True,
            ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


@dataclass
class AIStreamLoadResult:
    status: Literal["completed", "stopped"]
    raw_metrics: RawMetrics


class AIStreamLoadReference(BaseModel):
    """An item-owned selector, never a replacement workload or execution grant."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: StrictInt
    workload_id: UUID
    plan_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def require_version(self):
        if self.schema_version != 1:
            raise ValueError("Unsupported AI stream load reference version")
        return self


def resolve_ai_stream_load_plan(arguments, *, bundle, binding):
    """Read the owned reviewed JSON via the original fixed-action projection.

    Counterparts: fixed_action_context and case_operation._verification_source;
    the original claimed plan pin supplies the full version, not current case
    lookup, free text, tool parameters or a second runner configuration.
    """
    from src.application.runtime.case_action_binding import _digest, fixed_action_context

    formal = fixed_action_context(bundle)
    if formal is None:
        if bundle.get("case_execution") is not None or binding is not None or "ai_stream_load_ref" in arguments:
            raise ValueError("AI stream workload reference requires its fixed case action context")
        return AIStreamLoadPlan.model_validate(arguments.get("ai_stream_load_plan")), None
    if (binding is None or binding.context_sha256 != _digest(formal.execution_json())
            or any(getattr(binding, key) != getattr(formal, key) for key in (
                "project_id", "run_id", "run_item_id", "plan_id"))):
        raise ValueError("AI stream workload differs from its fixed case action binding")
    if set(arguments) != {"ai_stream_load_ref"}:
        raise ValueError("Formal AI stream workload requires its reviewed reference, not inline parameters")
    reference = AIStreamLoadReference.model_validate(arguments["ai_stream_load_ref"])
    step = next((step for step in formal.steps if step.item.key == binding.item_key), None)
    if (step is None or step.phase != "case" or binding.phase != step.phase
            or step.item.kind == "prepare" or not isinstance(step.content_json, dict)):
        raise ValueError("AI stream workload reference requires its owned formal case version")
    plan = AIStreamLoadPlan.model_validate(step.content_json.get("ai_stream_load_plan"))
    if reference.workload_id != plan.workload_id or reference.plan_sha256 != plan.fingerprint:
        raise ValueError("AI stream workload reference differs from its reviewed plan")
    return plan, {"project_id": formal.project_id, "run_id": formal.run_id, "run_item_id": formal.run_item_id,
        "plan_id": formal.plan_id, "item_key": step.item.key, "case_id": step.item.case_id,
        "case_version_id": step.item.case_version_id, "context_sha256": binding.context_sha256}


def ai_stream_performance_material_schemas():
    """Source-release inventory only; these schemas grant no execution rights."""
    from src.schemas.report import ReportHistoryIndexResult
    from src.modes.performance_testing_mode.plan_state import SLAResult
    from .ai_stream_metrics import _Load

    return {"load_plan": AIStreamLoadPlan.model_json_schema(),
        "load_reference": AIStreamLoadReference.model_json_schema(),
        "history_index_result": ReportHistoryIndexResult.model_json_schema(),
        "load_measurement": _Load.model_json_schema(),
        "sla_result": SLAResult.model_json_schema()}
