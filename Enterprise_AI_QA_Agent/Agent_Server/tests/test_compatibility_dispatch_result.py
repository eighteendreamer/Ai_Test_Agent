"""Original formal tool identity consumes detached Runner observations only."""
from copy import deepcopy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.api.routes.compatibility import router
from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.application.runtime.case_action_binding import bind_case_action
from src.application.runtime.tool_runtime_service import ToolExecutionContext
from src.application.runtime.tool_runtime_service import ToolRuntimeService
from src.modes.compatibility_testing_mode.runtime import CompatibilityTestingModeRuntime
from src.registry.tools import ToolRegistry
from src.schemas.tool_runtime import ModelToolCall
from tests.test_compatibility_case_assessment import source
from tests.test_compatibility_runner_persistence import settings_for


async def original(tmp_path, selection_form=None):
    context, jobs, job, *_ = await source()
    queue = CompatibilityRunnerService(settings=settings_for(tmp_path))
    runtime = CompatibilityTestingModeRuntime(runner_service=queue, tool_job_service=jobs)
    bundle = {**context.runtime_context(), "case_execution_managed": True, "attempt_id": "attempt"}
    if selection_form is not None:
        job.input_payload.update(selected_case_ids="launch,navigation" if selection_form == "string" else
            ["navigation", "launch", "launch"], selected_environment_ids="chrome,firefox" if selection_form == "string" else
            ["firefox", "chrome", "chrome"])
        job.metadata["case_action_binding"] = bind_case_action(bundle=bundle, arguments=job.input_payload,
            session_id="session", turn_id="turn").model_dump(mode="json")
        await jobs._store.save_job(job)
    tc = ToolExecutionContext(session_id="session", turn_id="turn", trace_id="trace", user_message="fixed matrix",
        normalized_input="fixed matrix", context_bundle=bundle, tool_job_id=job.id, tool_key=job.tool_key,
        call_id=job.call_id, server_approval_granted=True,
        case_action_binding=bind_case_action(bundle=bundle, arguments=job.input_payload, session_id="session", turn_id="turn"))
    dispatch = await runtime.handle(job.input_payload, tc)
    assert dispatch["phase"] == "dispatching"
    await jobs.mark_partial(job.id, summary=dispatch["summary"], output_payload=dispatch)
    arguments = {"action": "get_dispatch_result", "origin_tool_job_id": job.id,
        "dispatch_id": dispatch["dispatch_plan"]["dispatch_id"], "_case_action": {"item_key": "target"}}
    read_context = deepcopy(tc)
    read_context.call_id, read_context.tool_job_id = "read-call", "read-job"
    read_context.case_action_binding = bind_case_action(bundle=bundle, arguments=arguments, session_id="session", turn_id="turn")
    return runtime, queue, jobs, job, tc, read_context, arguments


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["queued", "assigned-expired", "completed", "failed"])
async def test_original_dispatch_results_are_read_only_and_never_domain_pass(tmp_path, phase):
    runtime, queue, jobs, job, _tc, read_context, arguments = await original(tmp_path)
    app = FastAPI()
    app.state.compatibility_runner_service = queue
    app.include_router(router, prefix="/api/v1")
    with TestClient(app) as http:
        if phase != "queued":
            registered = http.post("/api/v1/compatibility/runners/register", json={"runner_id": "original-runner",
                "capabilities": ["local_browser", "chrome", "firefox"], "max_parallel": 2,
                "metadata": {"assignment_fencing_version": 1}})
            assert registered.status_code == 200
            polled = http.post("/api/v1/compatibility/runners/original-runner/tasks/poll", params={"limit": 2})
            assert polled.status_code == 200 and len(polled.json()["tasks"]) == 2
            for task in polled.json()["tasks"]:
                if phase in {"completed", "failed"}:
                    response = http.post(f'/api/v1/compatibility/runners/original-runner/tasks/{task["task_id"]}/report',
                        json={"status": phase, "assignment_id": task["metadata"]["assignment_id"],
                            "result": {"passed": True, "summary": "Controlled Runner report; no domain verdict"}})
                    assert response.status_code == 200, response.text
            if phase == "assigned-expired":
                runner = queue._runners["original-runner"]
                queue._runners["original-runner"] = runner.model_copy(update={"heartbeat_at": "2000-01-01T00:00:00Z"})
                queue._save_state()
        before = queue._state_path.read_bytes(), deepcopy(queue._tasks), await jobs.get_job_detail(job.id)
        result = await runtime.handle(arguments, read_context)
        assert result["ok"] is True and result["status"] == "partial"
        assert result["execution_authority"] is False and result["adjudication_status"] == "not_assessed"
        assert result["scope"] == "compatibility_dispatch_observation_only"
        assert result["runner_terminal"] is (phase in {"completed", "failed"})
        assert {task["status"] for task in result["runner_results"]} == {"assigned" if phase == "assigned-expired" else phase}
        assert result["origin_tool_job_id"] == job.id and result["dispatch_id"] == arguments["dispatch_id"]
        assert (queue._state_path.read_bytes(), queue._tasks, await jobs.get_job_detail(job.id)) == before
        detached = deepcopy(result)
        result["runner_results"][0]["metadata"].clear()
        assert await runtime.handle(arguments, read_context) == detached
        assert (queue._state_path.read_bytes(), queue._tasks, await jobs.get_job_detail(job.id)) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["origin-job", "dispatch", "session", "turn", "attempt", "binding", "missing-task",
    "extra-task", "plan", "origin", "cases", "bundle-attempt"])
async def test_dispatch_query_rejects_different_original_scope_or_task_definition(tmp_path, drift):
    runtime, queue, jobs, job, _tc, context, arguments = await original(tmp_path)
    if drift == "origin-job":
        arguments["origin_tool_job_id"] = "unknown-job"
    elif drift == "dispatch":
        arguments["dispatch_id"] = "other-dispatch"
    elif drift in {"session", "turn"}:
        setattr(context, drift+"_id", "other")
    elif drift == "attempt":
        context.case_action_binding = context.case_action_binding.model_copy(update={"attempt_id": "other-attempt"})
    elif drift == "bundle-attempt":
        context.context_bundle["attempt_id"] = "other-attempt"
    elif drift == "binding":
        context.case_action_binding = None
    else:
        task_id = next(iter(queue._tasks))
        task = queue._tasks[task_id]
        if drift == "missing-task":
            del queue._tasks[task_id]
        elif drift == "extra-task":
            queue._tasks["extra-task"] = task.model_copy(deep=True, update={"task_id": "extra-task"})
        elif drift == "plan":
            task.plan_id = "other-plan"
        elif drift == "origin":
            task.metadata["case_action_origin"]["tool_job_id"] = "other-job"
        else:
            task.case_ids = ["unreviewed-case"]
        queue._save_state()
    before = queue._state_path.read_bytes(), deepcopy(queue._tasks), await jobs.get_job_detail(job.id)
    result = await runtime.handle(arguments, context)
    assert result["status"] == "failed" and result["error"] == "compatibility_dispatch_source_mismatch"
    assert "runner_results" not in result
    assert (queue._state_path.read_bytes(), queue._tasks, await jobs.get_job_detail(job.id)) == before


@pytest.mark.asyncio
async def test_governed_handler_records_read_observation_without_changing_original_dispatch(tmp_path):
    _runtime, queue, jobs, job, _tc, context, arguments = await original(tmp_path)
    tools = ToolRuntimeService(tool_job_service=jobs, compatibility_runner_service=queue)
    context.tool_job_id = ""
    before = queue._state_path.read_bytes(), deepcopy(queue._tasks), await jobs.get_job_detail(job.id)
    result = await tools.execute(ToolRegistry().get("compatibility-test-runner"),
        ModelToolCall(id="read-call", name="compatibility-test-runner", arguments=arguments), context)
    assert result.status == "partial" and result.output["runner_terminal"] is False
    saved = await jobs.get_job(result.job_id)
    assert saved.output_payload["scope"] == "compatibility_dispatch_observation_only"
    assert saved.metadata["case_action_binding"]["item_key"] == "target"
    assert saved.output_payload["origin_tool_job_id"] == job.id
    assert (queue._state_path.read_bytes(), queue._tasks, await jobs.get_job_detail(job.id)) == before


def test_public_context_cannot_query_a_formal_dispatch_or_grant_a_binding(tmp_path):
    app = FastAPI()
    app.state.compatibility_runner_service = CompatibilityRunnerService(settings=settings_for(tmp_path))
    with TestClient(app) as http:
        app.include_router(router, prefix="/api/v1")
        response = http.post("/api/v1/compatibility/plans/dispatch", json={
            "action": "get_dispatch_result", "dispatch_id": "other-dispatch", "origin_tool_job_id": "other-job",
            "context_bundle": {"case_action_binding": {"run_item_id": "injected"}}})
        assert response.status_code == 400
        assert "Runner结果" in response.json()["detail"]


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["string", "duplicates"])
async def test_original_legal_selection_encoding_is_shared_by_dispatch_and_read(tmp_path, form):
    runtime, _queue, _jobs, _job, _tc, context, arguments = await original(tmp_path, form)
    result = await runtime.handle(arguments, context)
    assert result["ok"] is True
    assert {task["environment_id"] for task in result["runner_results"]} == {"chrome", "firefox"}
    assert all(task["case_ids"] == ["launch", "navigation"] for task in result["runner_results"])
