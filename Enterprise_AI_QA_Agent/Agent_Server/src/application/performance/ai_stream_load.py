"""Frozen finite SDK workload; data alone never grants execution permission."""
from dataclasses import dataclass
import hashlib
import json
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from src.schemas.model_config import ModelInvocationParameters, ModelInvocationRequest, ModelTransportOptions
from .engine_adapter import RawMetrics


class AIStreamLoadStage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    concurrency: StrictInt = Field(ge=1)
    requests: StrictInt = Field(ge=1)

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
    def freeze(cls, *, model_runtime, model_key, request, stages):
        configuration = model_runtime.get_model_config(model_key)
        if configuration is None:
            raise ValueError("AI stream load requires an available model configuration")
        options = model_runtime.governed_transport_options()
        return cls(parameters=ModelInvocationParameters.from_configuration(configuration),
            runtime_parameters_json=json.dumps(model_runtime.get_invocation_runtime_parameters(
                model_key, transport_options=options), sort_keys=True, allow_nan=False),
            request_json=request.model_dump_json(), transport_options=options, stages=stages)

    @property
    def fingerprint(self):
        return hashlib.sha256(json.dumps(self.model_dump(mode="json"), sort_keys=True,
            ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


@dataclass
class AIStreamLoadResult:
    status: Literal["completed", "stopped"]
    raw_metrics: RawMetrics
