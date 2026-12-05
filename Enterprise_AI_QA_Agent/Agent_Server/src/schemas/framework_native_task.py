"""Original SDK execution position; not a dispatch or recovery permission."""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from src.schemas.framework_approval import FrameworkToolCallIdentity


NATIVE_TASK_KEY = "framework_native_task"


class FrameworkNativeToolTask(FrameworkToolCallIdentity):
    """Keep the SDK task ID before an ordinary tool can produce an effect."""

    graph_task_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    format_version: Literal["langgraph-1.2.12"] = "langgraph-1.2.12"
