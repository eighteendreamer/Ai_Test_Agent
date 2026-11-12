"""A frozen page-derived request is evidence, not tool or execution authority."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.schemas.framework_approval import approval_value_hash
from src.schemas.memory import MemoryPoint, MemoryWriteRequest
from src.schemas.memory_embedding_backfill import backfill_operation_id


def page_memory_id(session_id: str, turn_id: str, call_id: str, ordinal: int) -> str:
    return str(uuid5(NAMESPACE_URL, "enterprise-ai-qa-agent:page-memory:"
        + approval_value_hash([session_id, turn_id, call_id, ordinal])))


class PageMemoryIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    source_call_id: str = Field(min_length=1)
    source_ordinal: int = Field(ge=0)
    source_tool_key: str = ""
    tool_job_id: str = ""
    memory_id: str
    request: MemoryWriteRequest = Field(repr=False)
    asset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("schema_version", mode="before")
    @classmethod
    def integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Page Memory requires its integer version")
        return value

    @model_validator(mode="after")
    def validate_original(self):
        request = self.request
        if (not request.session_id or not request.turn_id or request.scope != "page" or request.kind != "page_knowledge"
            or request.turn_lease_token or request.compaction_key or request.compaction_owner_id
            or self.memory_id != page_memory_id(request.session_id, request.turn_id, self.source_call_id, self.source_ordinal)
            or request.metadata.get("memory_id") != self.memory_id or self.tool_job_id and not self.source_tool_key
            or any(key.startswith("embedding") or key.startswith("_framework_") or key == "normalized" for key in request.metadata)):
            raise ValueError("Page Memory request differs from its scoped source")
        values = self.model_dump(mode="json", exclude={"asset_sha256"})
        if approval_value_hash(values) != self.asset_sha256:
            raise ValueError("Page Memory original request digest differs")
        return self

    @classmethod
    def build(cls, request, *, source_call_id, source_ordinal=0, tool_job_id="", source_tool_key=""):
        identity = page_memory_id(request.session_id, request.turn_id, source_call_id, source_ordinal)
        request = request.model_copy(update={"metadata": {**request.metadata, "memory_id": identity}})
        values = dict(schema_version=1, source_call_id=source_call_id, source_ordinal=source_ordinal,
            tool_job_id=tool_job_id, source_tool_key=source_tool_key, memory_id=identity, request=request.model_dump(mode="json"))
        return cls(**values, asset_sha256=approval_value_hash(values))


class PageMemoryReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    intent: PageMemoryIntent = Field(repr=False)
    source_updated_at: datetime
    source_row_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    embedding_operation_id: str

    @model_validator(mode="after")
    def require_identity(self):
        if self.embedding_operation_id != backfill_operation_id(self.intent.memory_id, self.source_updated_at):
            raise ValueError("Page embedding operation differs from its frozen source revision")
        return self


@dataclass(frozen=True)
class PreparedPageMemory:
    point: MemoryPoint
    receipt: PageMemoryReceipt


class PageMemoryWriteResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    memory_id: str
    source_ordinal: int
    embedding_operation_id: str
    status: Literal["completed", "response_saved", "unknown", "unavailable"]
    row_committed: Literal[True] = True
    automatic_replay_allowed: Literal[False] = False


class PageMemoryReconciliation(BaseModel):
    """One safe observation of page evidence; it grants no execution rights."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["page_memory_projection_only"] = "page_memory_projection_only"
    memory_id: str
    observed_at: datetime
    snapshot_id: str
    source_store_present: bool
    memory_store_present: bool
    embedding_store_present: bool
    source_recorded: bool = False
    memory_row_present: bool
    source_call_id: str | None = None
    source_ordinal: int | None = None
    source_tool_key: str | None = None
    tool_job_id: str | None = None
    source_updated_at: datetime | None = None
    embedding_operation_id: str | None = None
    embedding_status: Literal["invoking", "completed", "unknown", "unavailable"] | None = None
    response_recorded: bool = False
    status: Literal["not_recorded", "source_verified", "unknown", "unavailable", "response_saved", "completed", "drifted"]
    reason_code: Literal["source_store_missing", "source_not_recorded", "memory_store_missing", "memory_row_missing",
        "source_proof_mismatch", "embedding_not_recorded", "embedding_effect_unknown", "embedding_configuration_unavailable",
        "embedding_response_saved", "all_page_evidence_verified"]
    automatic_replay_allowed: Literal[False] = False
