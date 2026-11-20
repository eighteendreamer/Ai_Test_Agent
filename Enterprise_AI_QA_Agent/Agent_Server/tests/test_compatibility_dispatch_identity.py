"""The existing queue's idempotency key binds one original dispatch definition."""
import asyncio
from copy import deepcopy

import pytest

from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.modes.compatibility_testing_mode.contracts import (
    CompatibilityDispatchPlan, CompatibilityModeCall, CompatibilityRunnerTask, RunnerSelector,
)
from src.schemas.compatibility_runner import (
    CompatibilityRunnerRegistrationRequest, CompatibilityRunnerTaskReportRequest,
)
from tests.test_compatibility_runner_persistence import settings_for


def dispatch():
    return CompatibilityDispatchPlan(dispatch_id="fixed-dispatch", plan_id="fixed-plan", plan_version=7,
        tasks=[CompatibilityRunnerTask(task_id=key, environment_id=key, case_ids=["reviewed-case"],
            runner_selector=RunnerSelector(provider="local_browser"),
            mode_calls=[CompatibilityModeCall(tool_key="smoke-suite-runner", reason="reviewed baseline",
                arguments={"target_url": "http://127.0.0.1:1/reviewed", "sample": 1})],
            metadata={"product": {"entrypoint": "http://127.0.0.1:1/reviewed"}, "source": {"version": 7}})
            for key in ("first", "second")])


def snapshot(service):
    return deepcopy(service._tasks), service._state_path.read_bytes() if service._state_path.exists() else None


@pytest.mark.parametrize("change", [
    "plan-id", "plan-version", "environment", "cases", "selector", "mode-calls",
    "product", "metadata", "omitted-product", "argument-type", "metadata-type",
    "task-id", "missing-task", "extra-task",
])
def test_dispatch_identity_cannot_reuse_a_different_definition_after_reload(tmp_path, change):
    async def exercise():
        settings, original = settings_for(tmp_path), dispatch()
        service = CompatibilityRunnerService(settings=settings)
        await service.enqueue_dispatch_plan(original)
        service = CompatibilityRunnerService(settings=settings)
        changed = original.model_copy(deep=True)
        if change == "plan-id":
            changed.plan_id = "other-plan"
        elif change == "plan-version":
            changed.plan_version += 1
        elif change == "environment":
            changed.tasks[0].environment_id = "other-environment"
        elif change == "cases":
            changed.tasks[0].case_ids = ["other-case"]
        elif change == "selector":
            changed.tasks[0].runner_selector.browser = "other-browser"
        elif change == "mode-calls":
            changed.tasks[0].mode_calls[0].arguments["target_url"] = "http://127.0.0.1:1/replacement"
        elif change == "product":
            changed.tasks[0].metadata["product"]["entrypoint"] = "http://127.0.0.1:1/replacement"
        elif change == "metadata":
            changed.tasks[0].metadata["source"]["version"] += 1
        elif change == "omitted-product":
            changed.tasks[0].metadata.pop("product")
        elif change == "argument-type":
            changed.tasks[0].mode_calls[0].arguments["sample"] = True
        elif change == "metadata-type":
            changed.tasks[0].metadata["source"]["version"] = 7.0
        elif change == "task-id":
            changed.tasks[0].task_id = "different-task"
        elif change == "missing-task":
            changed.tasks.pop()
        else:
            changed.tasks.append(changed.tasks[0].model_copy(update={"task_id": "extra"}))
        before = snapshot(service)
        with pytest.raises(ValueError, match="dispatch.*definition"):
            await service.enqueue_dispatch_plan(changed)
        assert snapshot(service) == before
        assert snapshot(CompatibilityRunnerService(settings=settings)) == before
    asyncio.run(exercise())


def test_cross_dispatch_task_collision_rejects_the_whole_batch_before_mutation(tmp_path):
    async def exercise():
        service = CompatibilityRunnerService(settings=settings_for(tmp_path))
        original = dispatch()
        await service.enqueue_dispatch_plan(original)
        changed = original.model_copy(deep=True)
        changed.dispatch_id = "different-dispatch"
        changed.tasks[0].task_id = "new-task-before-the-collision"
        before = snapshot(service)
        with pytest.raises(ValueError, match="dispatch.*definition"):
            await service.enqueue_dispatch_plan(changed)
        assert snapshot(service) == before
        assert "new-task-before-the-collision" not in service._tasks
    asyncio.run(exercise())


def test_duplicate_task_id_cannot_publish_a_partial_dispatch(tmp_path):
    async def exercise():
        service = CompatibilityRunnerService(settings=settings_for(tmp_path))
        original = dispatch()
        original.tasks[1].task_id = original.tasks[0].task_id
        before = snapshot(service)
        with pytest.raises(ValueError, match="dispatch.*definition"):
            await service.enqueue_dispatch_plan(original)
        assert snapshot(service) == before == ({}, None)
    asyncio.run(exercise())


@pytest.mark.parametrize("phase", ["queued", "completed", "recovery_required"])
def test_exact_replay_is_read_only_and_keeps_original_execution_state(tmp_path, phase):
    async def exercise():
        settings, original = settings_for(tmp_path), dispatch()
        service = CompatibilityRunnerService(settings=settings)
        await service.enqueue_dispatch_plan(original)
        if phase != "queued":
            await service.register_runner(CompatibilityRunnerRegistrationRequest(
                runner_id="owned-runner", capabilities=["local_browser"], max_parallel=2))
            tasks = (await service.poll_tasks("owned-runner", limit=2)).tasks
            assert len(tasks) == 2
            if phase == "completed":
                for task in tasks:
                    await service.report_task("owned-runner", task.task_id, CompatibilityRunnerTaskReportRequest(
                        status="completed", assignment_id=task.metadata["assignment_id"],
                        result={"summary": "Original controlled result"},
                        metadata={"executor": "controlled-executor"}))
        service = CompatibilityRunnerService(settings=settings)
        assert {task.status for task in service._tasks.values()} == {phase}
        before = snapshot(service)
        repeated = original.model_copy(deep=True)
        repeated.tasks.reverse()
        actual = await service.enqueue_dispatch_plan(repeated)
        assert [task.task_id for task in actual] == ["first", "second"]
        assert all(task == before[0][task.task_id] for task in actual)
        assert snapshot(service) == before
    asyncio.run(exercise())


def test_enqueue_response_and_input_cannot_mutate_committed_definition(tmp_path):
    async def exercise():
        service, original = CompatibilityRunnerService(settings=settings_for(tmp_path)), dispatch()
        response = await service.enqueue_dispatch_plan(original)
        before = snapshot(service)
        response[0].case_ids.append("response-injected")
        response[0].metadata["product"]["entrypoint"] = "http://127.0.0.1:1/response"
        original.tasks[1].metadata["product"]["entrypoint"] = "http://127.0.0.1:1/input"
        assert snapshot(service) == before
        replay = await service.enqueue_dispatch_plan(dispatch())
        replay[0].mode_calls.clear()
        assert snapshot(service) == before
    asyncio.run(exercise())


def test_dispatch_plan_version_cannot_be_replaced_by_task_metadata(tmp_path):
    async def exercise():
        service, original = CompatibilityRunnerService(settings=settings_for(tmp_path)), dispatch()
        for task in original.tasks:
            task.metadata["plan_version"] = 999
        queued = await service.enqueue_dispatch_plan(original)
        assert {task.metadata["plan_version"] for task in queued} == {original.plan_version}
        before = snapshot(service)
        assert await service.enqueue_dispatch_plan(original) == queued
        assert snapshot(service) == before
    asyncio.run(exercise())
