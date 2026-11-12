"""Frozen provider facts for a case embedding job, without replay authority."""
from __future__ import annotations

from datetime import datetime
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictBool, field_validator, model_validator, model_serializer

from src.schemas.framework_approval import approval_value_hash


class CaseEmbeddingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    content: str = Field(min_length=1, repr=False)
    environment: str
    mode_key: str
    model_key: str
    model_name: str
    provider: str
    transport: str
    model_id: str
    api_base_url: str = Field(repr=False)
    auth_type: str
    headers_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    use_cache: StrictBool

    @classmethod
    def build(cls, content, *, environment, mode_key, config):
        return cls(content=content, environment=environment, mode_key=mode_key,
            model_key=config.key, model_name=config.name, provider=config.provider,
            transport=config.transport, model_id=config.model_id, api_base_url=config.api_base_url,
            auth_type=config.auth_type, headers_sha256=approval_value_hash(config.extra_headers), use_cache=True)


class CaseEmbeddingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    vectors: list[list[FiniteFloat]] = Field(min_length=1, max_length=1, repr=False)
    model_name: str
    provider: str
    adapter: str
    original_dimension: int = Field(ge=1)
    stored_dimension: int = Field(ge=1)
    latency_ms: int = Field(ge=0)
    normalized: StrictBool
    embedding_version: str = Field(min_length=1)
    model_key: str
    model_id: str

    @model_validator(mode="after")
    def require_vector(self):
        if len(self.vectors[0]) != self.stored_dimension or not any(self.vectors[0]):
            raise ValueError("Case embedding response differs from its vector contract")
        return self

    @classmethod
    def from_result(cls, result):
        return cls(**{name: getattr(result, name) for name in cls.model_fields})


def case_embedding_operation_id(task_id):
    return str(uuid5(NAMESPACE_URL, f"enterprise-ai-qa-agent:case-embedding:{task_id}"))


class CaseEmbeddingOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1, 2]
    scope: Literal["case_embedding_provider_only"]
    operation_id: str
    task_id: str
    source_type: Literal["test_case_version"]
    source_id: str
    source_version: str
    project_id: str
    case_id: str
    case_version_id: str
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    execution_attempt: int = Field(ge=1, strict=True)
    worker_id: str = Field(min_length=1)
    invocation_id: str = Field(min_length=1, repr=False)
    request: CaseEmbeddingRequest = Field(repr=False)
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    started_at: datetime
    status: Literal["invoking", "completed", "unknown", "unavailable"]
    completed_at: datetime | None = None
    response: CaseEmbeddingResponse | None = Field(default=None, repr=False)
    error_type: str | None = None
    completion_intent_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @model_serializer(mode="wrap")
    def preserve_original_provider_facts(self, handler):
        data = handler(self)
        if self.schema_version == 1:
            data.pop("completion_intent_sha256", None)
        return data

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Case embedding operation requires an integer version")
        return value

    @model_validator(mode="after")
    def require_evidence(self):
        if (self.schema_version == 2) != (self.completion_intent_sha256 is not None):
            raise ValueError("Case embedding operation differs from its completion intent format")
        if self.operation_id != case_embedding_operation_id(self.task_id):
            raise ValueError("Case embedding operation identity differs from its job")
        if self.request_sha256 != approval_value_hash(self.request.model_dump(mode="json")):
            raise ValueError("Case embedding request differs from its frozen digest")
        if self.status == "invoking":
            if self.completed_at is not None or self.response is not None or self.error_type is not None:
                raise ValueError("Invoking case embedding cannot have an outcome")
        elif self.completed_at is None:
            raise ValueError("Case embedding outcome requires an observation time")
        if (self.response is not None) != (self.status == "completed"):
            raise ValueError("Case embedding response requires a completed operation")
        if self.response is not None:
            if self.error_type is not None:
                raise ValueError("Completed case embedding cannot have an error")
            if (self.response.model_key, self.response.model_id, self.response.model_name, self.response.provider) != (
                self.request.model_key, self.request.model_id, self.request.model_name, self.request.provider):
                raise ValueError("Case embedding response model differs from its frozen request")
        return self

    def source_identity(self):
        return tuple(getattr(self, key) for key in CASE_EMBEDDING_SOURCE_FIELDS)


CASE_EMBEDDING_SOURCE_FIELDS = ("task_id", "source_type", "source_id", "source_version", "project_id",
    "case_id", "case_version_id", "content_hash")
