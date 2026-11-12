"""Immutable applied source and safe result for a derived case vector replica."""
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal
import hashlib
import struct

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.schemas.framework_approval import approval_value_hash


def case_replica_metadata(operation):
    return {"project_id": operation.project_id, "case_version_id": operation.case_version_id,
        "status": "active", "environment": operation.request.environment}


@dataclass(frozen=True)
class AppliedCaseEmbeddingReplica:
    task_id: str
    operation_id: str
    application_sha256: str
    row_sha256: str
    embedding_version: str
    point_id: str
    source_updated_at: datetime
    vector: tuple[float, ...] = field(repr=False)
    metadata: tuple[tuple[str, str], ...] = field(repr=False)


@dataclass(frozen=True)
class CaseEmbeddingReplicaResult:
    task_id: str
    operation_id: str
    source_updated_at: datetime
    redis_key: str
    updated: bool
    replica_operation_id: str


class CaseEmbeddingReplicaTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    redis_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    index_name: str = Field(min_length=1)
    redis_key: str = Field(min_length=1)
    vector_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    metadata_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    def require_content(self, vector, metadata):
        vector_sha256 = hashlib.sha256(struct.pack(f"<{len(vector)}f", *vector)).hexdigest()
        if self.vector_sha256 != vector_sha256 or self.metadata_sha256 != approval_value_hash(metadata):
            raise ValueError("Replica target content differs from its authoritative source")


class CaseEmbeddingReplicaIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    scope: Literal["case_embedding_replica_only"]
    task_id: str
    operation_id: str
    application_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    row_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    embedding_version: str
    source_updated_at: datetime
    target: CaseEmbeddingReplicaTarget

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Replica intent requires an explicit integer version")
        return value

    @classmethod
    def from_source(cls, source, target):
        target.require_content(source.vector, dict(source.metadata))
        return cls(schema_version=1, scope="case_embedding_replica_only", task_id=source.task_id,
            operation_id=source.operation_id, application_sha256=source.application_sha256,
            row_sha256=source.row_sha256, embedding_version=source.embedding_version,
            source_updated_at=source.source_updated_at, target=target)


class CaseEmbeddingReplicaReceipt(CaseEmbeddingReplicaIntent):
    replica_operation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["intent_recorded", "verified"]
    intent_at: datetime
    verified_at: datetime | None

    def original_intent(self):
        return CaseEmbeddingReplicaIntent.model_validate(self.model_dump(include=set(CaseEmbeddingReplicaIntent.model_fields)))

    @model_validator(mode="after")
    def require_original_identity(self):
        if self.replica_operation_id != approval_value_hash(self.original_intent().model_dump(mode="json")):
            raise ValueError("Replica receipt identity differs from its original intent")
        if (self.status == "verified") != (self.verified_at is not None):
            raise ValueError("Replica receipt status has no corresponding verification observation")
        return self
