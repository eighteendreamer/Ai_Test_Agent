"""Original SDK execution position; not a dispatch or recovery permission."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from src.schemas.framework_approval import FrameworkToolCallIdentity


NATIVE_TASK_KEY = "framework_native_task"
CHILD_EXECUTION_KEY = "framework_child_execution"


class FrameworkNativeToolTask(FrameworkToolCallIdentity):
    """Keep the SDK task ID before an ordinary tool can produce an effect."""

    graph_task_id: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    task_path: str | None = Field(default=None, min_length=1)
    format_version: Literal["langgraph-1.2.12"] = "langgraph-1.2.12"


class FrameworkChildExecutionIdentity(BaseModel):
    """Durable nested graph identity carried by a domain ToolJob metadata envelope."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    checkpoint_namespace: str = Field(min_length=1)
    graph_task_id: str = Field(min_length=1)
    task_path: str = Field(min_length=1)
    thread_id: str = Field(min_length=1)
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    format_version: Literal["langgraph-1.2.12-child-v1"] = "langgraph-1.2.12-child-v1"


def child_execution_identity_from_metadata(
    metadata: dict[str, Any] | None,
    *,
    root_namespace: str = "",
) -> FrameworkChildExecutionIdentity | None:
    """Read child identity without granting recovery authority to legacy jobs."""
    value = (metadata or {}).get(CHILD_EXECUTION_KEY)
    if value is None:
        return None
    identity = FrameworkChildExecutionIdentity.model_validate(value)
    namespace = identity.checkpoint_namespace
    if "|" in namespace and any(not part for part in namespace.split("|")):
        raise ValueError("Child execution namespace contains an empty component")
    if root_namespace:
        if namespace != root_namespace and not namespace.startswith(root_namespace + "|"):
            raise ValueError("Child execution namespace is outside the owning root")
    elif namespace.startswith("|"):
        raise ValueError("Child execution namespace is outside the owning root")
    return identity


def child_execution_identity_from_native(native, *, thread_id: str, binding_fingerprint: str):
    """Project a nested native interrupt into the domain Job identity envelope."""
    if not native.checkpoint_namespace:
        return None
    if not native.task_path:
        raise ValueError("Nested native task has no persisted SDK task path")
    return FrameworkChildExecutionIdentity(
        checkpoint_namespace=native.checkpoint_namespace,
        graph_task_id=native.graph_task_id,
        task_path=native.task_path,
        thread_id=thread_id,
        binding_fingerprint=binding_fingerprint,
    )
