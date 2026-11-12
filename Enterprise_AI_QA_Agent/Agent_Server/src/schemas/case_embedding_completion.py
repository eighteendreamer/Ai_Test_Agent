"""Frozen completion scope and an atomic original-owner terminal receipt."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator, model_validator

from src.schemas.case_embedding_operation import CASE_EMBEDDING_SOURCE_FIELDS


class CaseEmbeddingCompletionDependencyDrift(ValueError):
    """A parsed completion references application evidence that is no longer intact."""


class CaseEmbeddingCompletionIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    scope: Literal["case_embedding_completion_intent_only"]
    task_id: str
    source_type: Literal["test_case_version"]
    source_id: str
    source_version: str
    project_id: str
    case_id: str
    case_version_id: str
    content_hash: str = Field(pattern=r"^[0-9a-f]{64}$")
    replica_required: StrictBool
    recorded_at: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Completion intent requires an explicit integer version")
        return value

    def source_identity(self):
        return tuple(getattr(self, key) for key in CASE_EMBEDDING_SOURCE_FIELDS)


class CaseEmbeddingCompletionReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    scope: Literal["case_embedding_original_job_completion_only"]
    task_id: str
    execution_attempt: int = Field(ge=1, strict=True)
    worker_id: str = Field(min_length=1)
    status: Literal["completed", "superseded"]
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    intent_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    operation_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    application_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    replica_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    case_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    version_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    embedding_version: str | None = None
    embedding_dimension: int | None = Field(default=None, ge=1, strict=True)
    redis_key: str | None = None
    recorded_at: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Completion receipt requires an explicit integer version")
        return value

    @model_validator(mode="after")
    def require_outcome_scope(self):
        if self.status == "completed":
            if any(value is None for value in (self.intent_sha256,self.operation_sha256,self.application_sha256,
                self.embedding_version,self.embedding_dimension)):
                raise ValueError("Completed case embedding receipt is missing its original effect evidence")
        elif any(value is not None for value in (self.operation_sha256,self.application_sha256,self.replica_sha256,
            self.embedding_version,self.embedding_dimension,self.redis_key)):
            raise ValueError("Superseded case embedding receipt cannot carry successful effects")
        return self
