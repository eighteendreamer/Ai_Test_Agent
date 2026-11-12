"""Maintenance embedding receipts carry evidence, never Agent execution rights."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
import hashlib
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, StrictBool, field_validator, model_validator

from src.infrastructure.storage_utils import serialize_datetime


def backfill_input_sha256(point) -> str:
    text = "\n".join(part for part in (point.summary, point.content) if part)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def backfill_operation_id(memory_id: str, source_updated_at: datetime) -> str:
    return str(uuid5(NAMESPACE_URL,
        f"enterprise-ai-qa-agent:memory-embedding-backfill:{memory_id}:{serialize_datetime(source_updated_at)}"))


class MemoryEmbeddingResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    vector: list[FiniteFloat] = Field(min_length=1, repr=False)
    model_name: str
    provider: str
    adapter: str
    original_dimension: int = Field(ge=1)
    stored_dimension: int = Field(ge=1)
    embedding_version: str
    normalized: StrictBool

    @model_validator(mode="after")
    def require_dimension(self):
        if len(self.vector) != self.stored_dimension:
            raise ValueError("Backfill response vector differs from its stored dimension")
        return self

    @classmethod
    def from_result(cls, result, index: int):
        return cls(vector=result.vectors[index], model_name=result.model_name, provider=result.provider,
            adapter=result.adapter, original_dimension=result.original_dimension,
            stored_dimension=result.stored_dimension, embedding_version=result.embedding_version,
            normalized=result.normalized)

    def metadata(self) -> dict:
        return {"embedding_model": self.model_name, "embedding_provider": self.provider,
            "embedding_adapter": self.adapter, "embedding_source_dimension": self.original_dimension,
            "embedding_dimension": self.stored_dimension, "embedding_version": self.embedding_version,
            "normalized": self.normalized}


class MemoryEmbeddingBackfillOperation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    scope: Literal["memory_embedding_backfill_only"] = "memory_embedding_backfill_only"
    operation_id: str = Field(min_length=1)
    memory_id: str = Field(min_length=1)
    source_updated_at: datetime
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    invocation_id: str = Field(min_length=1, repr=False)
    status: Literal["invoking", "completed", "unknown", "unavailable"]
    started_at: datetime
    completed_at: datetime | None = None
    response: MemoryEmbeddingResponse | None = Field(default=None, repr=False)
    error_type: str | None = None
    applied_at: datetime | None = None
    applied_row_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Backfill operation requires its explicit integer version")
        return value

    @model_validator(mode="after")
    def require_evidence(self):
        if self.operation_id != backfill_operation_id(self.memory_id, self.source_updated_at):
            raise ValueError("Backfill operation identity differs from its source revision")
        if self.status == "invoking":
            if self.completed_at is not None or self.response is not None or self.error_type is not None:
                raise ValueError("Invoking backfill operation cannot carry an outcome")
        elif self.completed_at is None:
            raise ValueError("Backfill outcome requires an observation time")
        if (self.status == "completed") != (self.response is not None):
            raise ValueError("Backfill response requires a completed operation")
        if self.status == "completed" and self.error_type is not None:
            raise ValueError("Completed backfill operation cannot carry an error")
        if ((self.applied_at is None) != (self.applied_row_sha256 is None)
            or self.applied_at is not None and self.status != "completed"):
            raise ValueError("Backfill application requires its completed response and physical row digest")
        return self


@dataclass(frozen=True)
class MemoryEmbeddingBackfillWork:
    operation: MemoryEmbeddingBackfillOperation
    may_invoke: bool


class MemoryEmbeddingBackfillReconciliation(BaseModel):
    """A scoped observation, without provider material or execution authority."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["memory_embedding_backfill_only"] = "memory_embedding_backfill_only"
    operation_id: str
    observed_at: datetime
    snapshot_id: str
    memory_id: str | None = None
    source_updated_at: datetime | None = None
    operation_status: Literal["invoking", "completed", "unknown", "unavailable"] | None = None
    status: Literal["not_recorded", "unknown", "unavailable", "response_saved", "applied", "drifted"]
    reason_code: Literal["operation_not_recorded", "provider_effect_unknown", "embedding_configuration_unavailable",
        "provider_response_recorded", "applied_row_verified", "source_missing", "source_changed",
        "source_embedded_without_application_receipt", "applied_row_drifted"]
    response_recorded: bool = False
    automatic_replay_allowed: Literal[False] = False
