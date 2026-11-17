from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

from src.schemas.session import SessionSummary
from src.schemas.tool_job import ToolArtifactRecord


class ReportHistoryIndexResult(BaseModel):
    """Derivative index receipt, separate from the immutable measured report."""
    tool_job_id: str
    source_kind: Literal["ai_stream_sdk"] = "ai_stream_sdk"
    status: Literal["saved", "failed", "not_configured"]
    retryable: bool
    reason: Literal["original_source_invalid", "history_index_unconfirmed"] | None = None


class ReportHistoryIndexAction(BaseModel):
    """Server-advertised selector; POST still validates the original source."""
    session_id: str
    tool_job_id: str
    source_kind: Literal["ai_stream_sdk"] = "ai_stream_sdk"


class ReportListEntry(BaseModel):
    session: SessionSummary
    artifacts: list[ToolArtifactRecord] = Field(default_factory=list)
    verifications: list[dict[str, Any]] = Field(default_factory=list)
    worker_dispatches: list[dict[str, Any]] = Field(default_factory=list)
    report_meta: dict[str, Any] = Field(default_factory=dict)
    report_session_id: str | None = None
    report_artifacts: list[ToolArtifactRecord] = Field(default_factory=list)
    ai_stream_history_action: ReportHistoryIndexAction | None = None


class ReportListPage(BaseModel):
    items: list[ReportListEntry] = Field(default_factory=list)
    limit: int
    offset: int
    has_more: bool = False
