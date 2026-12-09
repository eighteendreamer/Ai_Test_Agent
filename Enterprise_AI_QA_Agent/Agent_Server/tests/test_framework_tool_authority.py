import pytest

from src.runtime.framework_tool_authority import require_native_task_metadata
from src.runtime.store import ContinuationLeaseLostError


def _row(metadata):
    return {"id": "job-1", "metadata": metadata}


def test_child_execution_identity_is_immutable_after_native_projection():
    previous = _row({
        "framework_native_task": {"graph_task_id": "task-1"},
        "framework_child_execution": {
            "checkpoint_namespace": "agent:research|tools:task-1",
            "graph_task_id": "task-1",
            "task_path": "tools",
        },
    })
    with pytest.raises(ContinuationLeaseLostError, match="native task identity"):
        require_native_task_metadata(previous, {
            "framework_native_task": previous["metadata"]["framework_native_task"],
            "framework_child_execution": {
                **previous["metadata"]["framework_child_execution"],
                "task_path": "foreign",
            },
        }, replacement=True)


def test_legacy_native_job_without_child_identity_remains_compatible():
    previous = _row({"framework_native_task": {"graph_task_id": "task-1"}})
    require_native_task_metadata(previous, {
        "framework_native_task": previous["metadata"]["framework_native_task"],
    }, replacement=True)
