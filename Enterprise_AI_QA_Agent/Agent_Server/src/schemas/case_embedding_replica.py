"""Immutable applied source and safe result for a derived case vector replica."""
from dataclasses import dataclass, field
from datetime import datetime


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
