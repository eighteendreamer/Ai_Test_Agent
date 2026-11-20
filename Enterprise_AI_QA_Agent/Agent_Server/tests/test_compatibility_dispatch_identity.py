"""The existing queue's idempotency key binds one original dispatch definition."""
import asyncio
from copy import deepcopy
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes.compatibility import router
from src.application.compatibility.runner_journal import reconcile_runner_journal_entry
from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.core.log_format import ContextFormatter
from src.modes.compatibility_testing_mode.contracts import (
    CompatibilityDispatchPlan, CompatibilityModeCall, CompatibilityRunnerTask, RunnerSelector,
)
from src.modes.compatibility_testing_mode.runner_dispatcher import CompatibilityRunnerDispatcher
from src.schemas.compatibility_runner import (
    CompatibilityRunnerRegistrationRequest, CompatibilityRunnerTaskReportRequest,
)
from tests.test_compatibility_frozen_plan import matrix_plan
from tests.test_compatibility_runner_persistence import settings_for


def dispatch():
    return CompatibilityDispatchPlan(dispatch_id="fixed-dispatch", plan_id="fixed-plan", plan_version=7,
        tasks=[CompatibilityRunnerTask(task_id=key, environment_id=key, case_ids=["reviewed-case"],
            runner_selector=RunnerSelector(provider="local_browser"),
            mode_calls=[CompatibilityModeCall(tool_key="smoke-suite-runner", reason="reviewed baseline",
                arguments={"target_url": "http://127.0.0.1:1/reviewed", "sample": 1})],
            metadata={"product": {"entrypoint": "http://127.0.0.1:1/reviewed"}, "source": {"version": 7},
                "case_action_origin": {"tool_job_id": "original-unit-job"}})
            for key in ("first", "second")])


def snapshot(service):
    return deepcopy(service._tasks), service._state_path.read_bytes() if service._state_path.exists() else None


@pytest.mark.parametrize("change", [
    "plan-id", "plan-version", "environment", "cases", "selector", "mode-calls",
    "product", "metadata", "omitted-product", "omitted-origin", "argument-type", "metadata-type",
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
        elif change == "omitted-origin":
            changed.tasks[0].metadata.pop("case_action_origin")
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


@pytest.mark.parametrize("fenced", [False, True])
@pytest.mark.parametrize("native_metadata", [False, True])
def test_report_cannot_replace_or_inject_dispatch_sources_and_still_reconciles(tmp_path, caplog, fenced, native_metadata):
    """Real native dispatch, JSON, ASGI report/replay and shared journal reader."""
    settings = settings_for(tmp_path)
    service = CompatibilityRunnerService(settings=settings)
    original = CompatibilityRunnerDispatcher().build_dispatch_plan(plan=matrix_plan(),
        selected_case_ids=["launch"], selected_environment_ids=["chrome"])
    original.tasks[0].metadata["case_action_origin"] = {"tool_job_id": "original-unit-job"}
    if not native_metadata:
        # Existing legacy task records need no new schema or invented source.
        original.tasks[0].metadata.clear()
    asyncio.run(service.enqueue_dispatch_plan(original))
    app = FastAPI()
    app.state.compatibility_runner_service = service
    app.include_router(router, prefix="/api/v1")
    with TestClient(app) as http:
        registered = http.post("/api/v1/compatibility/runners/register", json={
            "runner_id": "original-runner", "capabilities": ["local_browser", "chrome"],
            "metadata": {"assignment_fencing_version": 1} if fenced else {},
        })
        assert registered.status_code == 200, registered.text
        polled = http.post("/api/v1/compatibility/runners/original-runner/tasks/poll")
        assert polled.status_code == 200, polled.text
        [task] = polled.json()["tasks"]
        report = {
            "status": "completed", "assignment_id": task["metadata"]["assignment_id"] if fenced else None,
            "result": {"summary": "Controlled report; no actual target execution"},
            "metadata": {
                "product": {"entrypoint": "http://127.0.0.1:1/replacement"},
                "product_access_manifest": {"manifest_id": "unreviewed-manifest"},
                "environment": {"environment_id": "unreviewed-environment"},
                "cases": [{"case_id": "unreviewed-case"}], "plan_version": 999,
                "case_action_origin": {"tool_job_id": "report-injected-job"},
                "executor": "controlled-executor", "observed_detail": {"count": 3},
            },
        }
        path = f'/api/v1/compatibility/runners/original-runner/tasks/{task["task_id"]}/report'
        response = http.post(path, json=report)
        assert response.status_code == 200, response.text
        stored = response.json()
        frozen_keys = {"product", "product_access_manifest", "environment", "cases", "plan_version", "case_action_origin"}
        assert {k: v for k, v in stored["metadata"].items() if k in frozen_keys} == {
            k: v for k, v in task["metadata"].items() if k in frozen_keys
        }
        assert stored["metadata"]["executor"] == "controlled-executor"
        assert stored["metadata"]["observed_detail"] == {"count": 3}
        [record] = [r for r in caplog.records if r.message == "compatibility_report_dispatch_metadata_ignored"]
        rendered = ContextFormatter("%(message)s").format(record)
        diagnostics = json.loads(rendered.split(" diagnostics=", 1)[1])
        assert diagnostics["reason_code"] == "dispatch_metadata_owned"
        assert diagnostics["ignored_key_count"] == 6
        assert "replacement" not in rendered and "unreviewed" not in rendered
        # Fenced report receipts remain tied to the FULL submitted payload,
        # including ignored attempts to replace a source, rather than rewriting it.
        before = snapshot(service)
        entry = {"assignment": task["metadata"]["assignment_id"], "phase": "report_ready",
            "task": task, "payload": report}
        classification = reconcile_runner_journal_entry(runner_id="original-runner", entry=entry, server_task=stored)
        assert classification.reason_code == ("report_verified" if fenced else "journal_report_identity_drift")
        if fenced:
            assert http.post(path, json=report).json() == stored
            assert snapshot(service) == before
            different = deepcopy(report)
            different["metadata"]["plan_version"] = 998
            rejected = http.post(path, json=different)
            assert rejected.status_code == 409, rejected.text
            # The conflicting report may append a non-authoritative observation;
            # it cannot replace task/Runner state or the authoritative receipt.
            assert service._tasks == before[0]
        committed = snapshot(service)
        reloaded = CompatibilityRunnerService(settings=settings)
        assert snapshot(reloaded) == committed
        assert asyncio.run(reloaded.enqueue_dispatch_plan(original))[0].model_dump(mode="json") == stored
        assert snapshot(reloaded) == committed


def test_journal_must_not_verify_legacy_report_that_replaced_the_frozen_source():
    """Old report projection with a matching receipt is still source drift."""
    from tests.test_compatibility_runner_reconciliation import local_entry, server_task
    entry = local_entry()
    entry["task"]["metadata"]["product"] = {"entrypoint": "http://127.0.0.1:1/reviewed"}
    entry["payload"]["metadata"] = {"product": {"entrypoint": "http://127.0.0.1:1/replacement"}}
    observed = server_task(entry)
    observed["metadata"]["product"] = deepcopy(entry["payload"]["metadata"]["product"])
    before = deepcopy((entry, observed))
    classification = reconcile_runner_journal_entry(runner_id="runner-1", entry=entry, server_task=observed)
    assert classification.status == "drifted"
    assert classification.execution_authority is False
    assert (entry, observed) == before


def test_interactive_dispatch_cannot_invent_formal_origin_from_public_payload(tmp_path):
    service = CompatibilityRunnerService(settings=settings_for(tmp_path))
    app = FastAPI()
    app.state.compatibility_runner_service = service
    app.include_router(router, prefix="/api/v1")
    injected = {"tool_job_id": "public-injected-job", "call_id": "public-injected-call",
        "case_action_binding": {"run_item_id": "public-injected-item"}}
    with TestClient(app) as http:
        response = http.post("/api/v1/compatibility/plans/dispatch", json={
            "plan": matrix_plan().model_dump(mode="json"), "selected_case_ids": ["launch"],
            "selected_environment_ids": ["chrome"], "case_action_origin": injected,
            "context_bundle": {"case_action_origin": injected, **injected},
        })
        assert response.status_code == 200, response.text
        assert response.json()["phase"] == "dispatching"
        [task] = asyncio.run(service.list_tasks())
        assert "case_action_origin" not in task.metadata
        assert "case_action_origin" not in response.json()["runner_queue"]["tasks"][0]["metadata"]


@pytest.mark.parametrize("field,original,replacement", [
    ("plan_version", 7, 7.0),
    ("product", {"reviewed": 1}, {"reviewed": True}),
    ("cases", [{"value": 1}], [{"value": 1.0}]),
    ("plan_version", 7, float("nan")),
])
def test_journal_preserves_json_type_in_dispatch_source_comparison(field, original, replacement):
    from tests.test_compatibility_runner_reconciliation import local_entry, server_task
    entry = local_entry()
    entry["task"]["metadata"][field] = original
    observed = server_task(entry)
    observed["metadata"][field] = replacement
    before = deepcopy((entry, observed))
    classification = reconcile_runner_journal_entry(runner_id="runner-1", entry=entry, server_task=observed)
    assert classification.status == "drifted"
    assert classification.execution_authority is False
    assert (entry, observed) == before
