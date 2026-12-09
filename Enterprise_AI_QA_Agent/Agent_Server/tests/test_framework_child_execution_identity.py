import pytest
from pydantic import ValidationError

from src.schemas.framework_native_task import (
    CHILD_EXECUTION_KEY,
    FrameworkChildExecutionIdentity,
    child_execution_identity_from_native,
    child_execution_identity_from_metadata,
)


def identity(**overrides):
    value = {
        "checkpoint_namespace": "agent:research|tools:task-1",
        "graph_task_id": "task-1",
        "task_path": "/agent:research/tools/task-1",
        "thread_id": "thread-1",
        "binding_fingerprint": "a" * 64,
    }
    value.update(overrides)
    return value


def test_child_identity_requires_complete_frozen_native_position():
    with pytest.raises(ValidationError):
        FrameworkChildExecutionIdentity.model_validate({**identity(), "task_path": ""})
    with pytest.raises(ValidationError):
        FrameworkChildExecutionIdentity.model_validate({**identity(), "binding_fingerprint": "foreign"})


def test_legacy_tool_job_without_child_identity_remains_compatible():
    assert child_execution_identity_from_metadata({"other": "value"}) is None


@pytest.mark.parametrize("changed", ["graph_task_id", "task_path", "checkpoint_namespace"])
def test_child_identity_rejects_missing_or_drifted_material(changed):
    value = identity()
    value.pop(changed)
    with pytest.raises((ValidationError, ValueError)):
        child_execution_identity_from_metadata({CHILD_EXECUTION_KEY: value})


def test_child_identity_requires_namespace_within_owning_root_and_native_path():
    with pytest.raises(ValueError, match="outside"):
        child_execution_identity_from_metadata(
            {CHILD_EXECUTION_KEY: identity(checkpoint_namespace="other|tools:task-1")},
            root_namespace="agent:research",
        )
    with pytest.raises(ValueError, match="task_path"):
        child_execution_identity_from_metadata(
        {CHILD_EXECUTION_KEY: identity(task_path="")}
        )


def test_child_identity_rejects_empty_namespace_component():
    with pytest.raises(ValueError, match="empty"):
        child_execution_identity_from_metadata(
            {CHILD_EXECUTION_KEY: identity(checkpoint_namespace="agent:research||tools:task-1")}
        )


def test_nested_native_interrupt_projects_domain_identity_and_root_does_not():
    from types import SimpleNamespace

    nested = SimpleNamespace(
        checkpoint_namespace="agent:research|tools:task-1",
        graph_task_id="task-1",
        task_path="tools",
    )
    projected = child_execution_identity_from_native(
        nested, thread_id="thread-1", binding_fingerprint="a" * 64)
    assert projected.task_path == "tools"
    root = SimpleNamespace(checkpoint_namespace="", graph_task_id="root", task_path="tools")
    assert child_execution_identity_from_native(
        root, thread_id="thread-1", binding_fingerprint="a" * 64) is None


def test_execution_task_path_reads_fixed_sdk_metadata_only():
    from types import SimpleNamespace
    from src.application.deep_agents.native_interrupts import executing_tool_task_path

    runtime = SimpleNamespace(config={"metadata": {"langgraph_path": ("push", ("agent",), 2)}})
    assert executing_tool_task_path(runtime) == "~push, ~agent, 0000000002"
    with pytest.raises(Exception, match="no SDK task path"):
        executing_tool_task_path(SimpleNamespace(config={"metadata": {}}))


def test_malformed_child_metadata_is_rejected_at_job_decode_boundary():
    from src.runtime.postgres_tool_job_store import _job_from_row

    row = {
        "id": "job", "session_id": "session", "turn_id": "turn", "trace_id": "trace",
        "call_id": "call", "tool_key": "inspect", "tool_name": "inspect", "status": "queued",
        "attempt": 1, "input_payload": {}, "output_payload": {}, "summary": "",
        "error_message": None, "artifact_count": 0, "created_at": None, "updated_at": None,
        "heartbeat_at": None, "started_at": None, "completed_at": None,
        "metadata": {CHILD_EXECUTION_KEY: {"checkpoint_namespace": "nested"}},
    }
    with pytest.raises(ValidationError):
        _job_from_row(row)


@pytest.mark.parametrize("child_material", [identity(), {}, None])
def test_root_pending_originals_reject_child_metadata_before_projection(monkeypatch, child_material):
    from types import SimpleNamespace
    from langchain_core.messages import AIMessage
    from src.runtime import framework_message_pending_reader as reader
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from src.schemas.framework_approval import framework_tool_call_id
    from src.schemas.framework_native_task import FrameworkNativeToolTask, NATIVE_TASK_KEY
    from src.schemas.tool_job import ToolJobStatus

    binding = SimpleNamespace(binding_id="binding", turn_id="turn", session_id="session",
        fingerprint="a" * 64, thread_id="thread")
    position = FrameworkNativeToolTask(checkpoint_namespace="", source_message_id="source",
        tool_call_id="call", tool_name="inspect", arguments={}, graph_task_id="task",
        thread_id=binding.thread_id, binding_fingerprint=binding.fingerprint)
    task = SimpleNamespace(id="task", name="tools", error=None, interrupts=(), state=None, result=None)
    native = SimpleNamespace(snapshot=SimpleNamespace(next=("tools",), tasks=(task,), interrupts=(),
        values={"messages": [AIMessage(id="source", content="", tool_calls=[
            {"id": "call", "name": "inspect", "args": {}}])]}))
    job = SimpleNamespace(id="job", session_id="session", turn_id="turn",
        status=ToolJobStatus.completed, completed_at=True, tool_key="inspect", input_payload={},
        call_id=framework_tool_call_id(binding, position),
        metadata={"framework_binding_id": "binding", NATIVE_TASK_KEY: position.model_dump(mode="json")})
    projected = []
    monkeypatch.setattr(reader, "read_unapproved_tool_materials",
        lambda *args, **kwargs: projected.append(True) or [])
    assert reader.require_pending_tool_originals(None, binding, native, [job],
        event_log=[], projected_outputs=[]) == ()
    assert projected == [True]
    job.metadata[CHILD_EXECUTION_KEY] = child_material
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="root"):
        reader.require_pending_tool_originals(None, binding, native, [job],
            event_log=[], projected_outputs=[])
    assert projected == [True]
