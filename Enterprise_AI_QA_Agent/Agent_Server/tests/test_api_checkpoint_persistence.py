from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.modes.api_testing_mode.campaign_state import ApiTestTask, ExecutionPolicy
from src.modes.api_testing_mode.coordinator import ApiTestCoordinator
from src.modes.api_testing_mode.credential_manager import CredentialManager
from src.modes.api_testing_mode.subagent_coordinator import ApiSubagentCoordinator
from src.modes.api_testing_mode.task_pool import ApiTaskPool


def _failed_checkpoint(event_type, task, _tasks):
    if event_type == "task_running":
        raise OSError("private checkpoint callback detail")


@pytest.mark.asyncio
async def test_campaign_checkpoint_failure_blocks_direct_request_dispatch(caplog):
    task = ApiTestTask(task_id="read", method="GET", path="/resource", status="ready")
    executed: list[str] = []

    async def execute(current):
        executed.append(current.task_id)
        current.status = "completed"
        return current

    runner = ApiTestCoordinator(
        pool=ApiTaskPool([task]),
        policy=ExecutionPolicy(max_retries=1),
        executor_fn=execute,
        checkpoint_callback=_failed_checkpoint,
    )

    with pytest.raises(RuntimeError, match="checkpoint"):
        await runner.run_all()

    assert executed == []
    record, = [item for item in caplog.records if item.getMessage() == "api_campaign_checkpoint_persist_failed"]
    assert record.task_id == "read"
    assert record.event_type == "task_running"
    assert record.error_type == "OSError"
    assert "private checkpoint callback detail" not in caplog.text


@pytest.mark.asyncio
async def test_worker_campaign_checkpoint_failure_blocks_subagent_dispatch():
    task = ApiTestTask(task_id="write", method="POST", path="/resource", execution_mode="write", status="ready")
    dispatched: list[dict] = []

    class Runtime:
        async def dispatch(self, *, payload, context):
            dispatched.append({"payload": payload, "context": context})
            return {"status": "completed", "workers": []}

    runner = ApiSubagentCoordinator(
        pool=ApiTaskPool([task]),
        policy=ExecutionPolicy(max_retries=1),
        coordinator_runtime_service=Runtime(),
        session_store=SimpleNamespace(),
        parent_context={"session_id": "parent", "turn_id": "turn"},
        credential_manager=CredentialManager(),
        checkpoint_callback=_failed_checkpoint,
    )

    with pytest.raises(RuntimeError, match="checkpoint"):
        await runner._dispatch_batch([task])

    assert dispatched == []


@pytest.mark.asyncio
async def test_completed_request_is_not_reclassified_when_terminal_checkpoint_fails():
    task = ApiTestTask(task_id="read", method="GET", path="/resource", status="ready")
    executed: list[str] = []

    async def execute(current):
        executed.append(current.task_id)
        current.status = "completed"
        current.request_outcome = "completed"
        current.response_status = 200
        current.response_body = {"value": "observed"}
        return current

    def fail_terminal_checkpoint(event_type, _task, _tasks):
        if event_type == "task_completed":
            raise OSError("private terminal checkpoint detail")

    runner = ApiTestCoordinator(
        pool=ApiTaskPool([task]),
        policy=ExecutionPolicy(max_retries=1),
        executor_fn=execute,
        checkpoint_callback=fail_terminal_checkpoint,
    )

    with pytest.raises(RuntimeError, match="checkpoint"):
        await runner.run_all()

    assert executed == ["read"]
    assert task.status == "completed"
    assert task.request_outcome == "completed"
    assert task.response_body == {"value": "observed"}
