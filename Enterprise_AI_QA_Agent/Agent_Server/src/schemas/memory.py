from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


MemoryScope = Literal["session", "global", "page", "artifact"]
MemoryKind = Literal["episodic", "semantic", "page_knowledge", "verification", "artifact", "observation"]
MEMORY_EMBEDDING_OPERATION_ID_KEY = "_framework_embedding_operation_id"
MEMORY_EMBEDDING_OPERATION_STATUS_KEY = "_framework_embedding_operation_status"


class MemoryPoint(BaseModel):
    id: str
    scope: MemoryScope = "session"
    kind: MemoryKind = "episodic"
    content: str
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    score: float | None = None
    session_id: str | None = None
    turn_id: str | None = None
    trace_id: str | None = None
    source: str | None = None
    stale: bool = False
    created_at: datetime
    updated_at: datetime
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("metadata", mode="before")
    @classmethod
    def hide_internal_embedding_operation(cls, value):
        if not isinstance(value, dict):
            return value
        return {
            key: item for key, item in value.items()
            if key not in {MEMORY_EMBEDDING_OPERATION_ID_KEY, MEMORY_EMBEDDING_OPERATION_STATUS_KEY}
        }


class MemorySearchRequest(BaseModel):
    query: str
    session_id: str | None = None
    trace_id: str | None = None
    scope: MemoryScope | None = None
    scopes: list[MemoryScope] = Field(default_factory=list)
    kinds: list[MemoryKind] = Field(default_factory=list)
    top_k: int = 6
    include_stale: bool = False
    tags: list[str] = Field(default_factory=list)
    day_window: int = 7
    metadata_filters: dict[str, Any] = Field(default_factory=dict)


class MemoryVectorRecord(BaseModel):
    """Internal replica export; no messages, credentials or model API settings."""
    id: str
    embedding: list[float]
    stale: bool = False
    metadata: dict[str, Any] = Field(default_factory=dict)
    updated_at: datetime | None = None


class MemorySearchResult(BaseModel):
    query: str
    hits: list[MemoryPoint] = Field(default_factory=list)
    prompt_blocks: list[str] = Field(default_factory=list)
    source_count: int = 0
    total_session_docs: int = 0
    total_global_docs: int = 0
    total_docs: int = 0
    backend: str = ""


class MemoryWriteRequest(BaseModel):
    scope: MemoryScope = "session"
    kind: MemoryKind = "episodic"
    content: str
    summary: str = ""
    tags: list[str] = Field(default_factory=list)
    session_id: str | None = None
    turn_id: str | None = None
    trace_id: str | None = None
    source: str | None = None
    stale: bool = False
    turn_lease_token: str | None = Field(default=None, exclude=True)
    compaction_key: str | None = Field(default=None, exclude=True)
    compaction_owner_id: str | None = Field(default=None, exclude=True)
    metadata: dict[str, Any] = Field(default_factory=dict)
