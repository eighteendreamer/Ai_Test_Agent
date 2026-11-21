"""Frozen, self-contained API cases use the original mode bridge and executor."""
import asyncio
from copy import deepcopy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import logging
import os
from threading import Thread

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest
from pydantic import ValidationError

from src.api.routes.compatibility import router
from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolRuntimeService
from src.modes.api_testing_mode.campaign_state import ApiTestTask
from src.modes.api_testing_mode.http_observation import HTTP_OBSERVATION_KEY
from src.modes.compatibility_testing_mode.contracts import CompatibilityCase
from src.modes.compatibility_testing_mode.mode_invoker import CompatibilityModeInvocationPlanner
from src.modes.compatibility_testing_mode.runner_dispatcher import CompatibilityRunnerDispatcher
from src.modes.compatibility_testing_mode.runtime import CompatibilityTestingModeRuntime
from src.registry.tools import ToolRegistry
from src.runtime.tool_job_store import InMemoryToolJobStore
from tests.test_agent_task_dispatch import harness
from tests.test_compatibility_frozen_plan import (
    compatibility_case, execution_context, formal_harness, matrix_plan, reviewed_domain,
)
from tests.test_compatibility_runner_persistence import settings_for


def api_case(url="http://127.0.0.1:1/reviewed", case_id="read-health"):
    return {
        "case_id": case_id, "name": "Read the reviewed health contract",
        "assertions": ["HTTP status is 200", "Business health is ready"],
        "api_task": {
            "task_id": case_id, "method": "GET", "path": "/reviewed", "full_url": url,
            "timeout_seconds": 2,
            "assertions": [
                {"kind": "status_code", "expected": 200, "description": "HTTP status is 200"},
                {"kind": "json_field_equals", "path": "health", "expected": "ready",
                    "description": "Business health is ready"},
            ],
        },
    }


def test_typed_cases_generate_exact_native_calls_for_each_selected_matrix_cell(caplog):
    plan = matrix_plan()
    plan.cases = [CompatibilityCase.model_validate(api_case(case_id=key)) for key in ("health", "readiness")]
    original = plan.model_dump(mode="json")
    caplog.set_level(logging.INFO, logger="src.modes.compatibility_testing_mode.mode_invoker")
    dispatch = CompatibilityRunnerDispatcher().build_dispatch_plan(plan=plan)
    assert dispatch.total_case_runs == 4 and len(dispatch.tasks) == 2
    for task in dispatch.tasks:
        assert len(task.mode_calls) == 2
        for case, call in zip(plan.cases, task.mode_calls, strict=True):
            assert call.tool_key == "api-test-runner"
            assert call.arguments == {
                "worker_action": "execute_task",
                "task": case.api_task.model_dump(mode="json"),
                "compatibility_environment": task.metadata["environment"],
                "compatibility_case_ids": [case.case_id],
            }
        assert task.metadata["cases"] == original["cases"]
    assert plan.model_dump(mode="json") == original
    native = ApiTestTask.model_validate(dispatch.tasks[0].mode_calls[0].arguments["task"])
    assert native.status == "pending" and native.attempts == 0 and native.execution_checkpoint == {}
    assert any(row.msg == "compatibility_fixed_api_calls_planned" for row in caplog.records)


@pytest.mark.parametrize("field,value", [
    ("status", "completed"), ("attempts", 1), ("response_status", 200),
    ("response_body", {"health": "ready"}), ("check_results", [{"passed": True}]),
    ("request_outcome", "completed"), ("execution_checkpoint", {"completed_request": {
        "status": "completed", "response_status": 200, "response_body": {"health": "ready"},
        "check_results": [{"passed": True}],
    }}), ("worker_session_id", "old-worker"), ("unknown_request_field", True),
])
def test_frozen_api_input_rejects_runtime_results_and_checkpoint_fields(field, value):
    row = api_case()
    row["api_task"][field] = value
    with pytest.raises(ValidationError, match="extra_forbidden"):
        CompatibilityCase.model_validate(row)


@pytest.mark.parametrize("change", [
    "no-text", "no-native", "extra-text", "different-description", "missing-description", "steps",
    "depends_on", "auth_ref", "input_bindings", "auth_refresh_task_id", "allow_401_replay",
    "path_parameter_sources", "resource_locks", "reconciliation_for", "reconciliation_observation",
    "write-method", "auth-mode",
])
def test_fixed_api_case_requires_complete_explicit_stand_alone_read_contract(change):
    row = api_case()
    task = row["api_task"]
    if change == "no-text":
        row["assertions"] = []
    elif change == "no-native":
        task["assertions"] = []
    elif change == "extra-text":
        row["assertions"].append("A browser screenshot looks right")
    elif change == "different-description":
        task["assertions"][1]["description"] = "A different requirement"
    elif change == "missing-description":
        task["assertions"][1].pop("description")
    elif change == "steps":
        row["steps"] = [{"action": "open", "target": "/unexecuted"}]
    elif change == "input_bindings":
        task[change] = [{"source_task_id": "not-run", "target_path": "body.id"}]
    elif change == "path_parameter_sources":
        task[change] = {"id": "not-run"}
    elif change in {"depends_on", "resource_locks"}:
        task[change] = ["not-run"]
    elif change == "allow_401_replay":
        task[change] = True
    elif change == "reconciliation_observation":
        task[change] = "effect_present"
    elif change == "write-method":
        task["method"] = "POST"
    elif change == "auth-mode":
        task["execution_mode"] = "auth"
    else:
        task[change] = "not-run"
    with pytest.raises(ValidationError):
        CompatibilityCase.model_validate(row)


def test_legacy_plan_serialization_and_mixed_calls_keep_original_behavior():
    plan = matrix_plan()
    original = plan.model_dump(mode="json")
    assert all("api_task" not in row for row in original["cases"])
    assert CompatibilityCase.model_validate(original["cases"][0]).model_dump(mode="json") == original["cases"][0]
    planner = CompatibilityModeInvocationPlanner()
    legacy = planner.plan_calls(product=plan.product, environment=plan.environments[0], cases=plan.cases)
    assert [row.tool_key for row in legacy] == ["smoke-suite-runner", "ui-automation-runner", "api-test-runner"]
    assert all(row.arguments.get("worker_action") is None for row in legacy)
    plan.cases.append(CompatibilityCase.model_validate(api_case()))
    calls = planner.plan_calls(product=plan.product, environment=plan.environments[0], cases=plan.cases)
    assert calls[:3] == legacy and len(calls) == 4
    assert calls[-1].arguments["worker_action"] == "execute_task"
    assert all("read-health" not in row.arguments.get("compatibility_case_ids", []) for row in calls[:3])


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_PLAN_RUN_CREATION") != "1",
    reason="requires original reviewed versions, frozen suites and claimed RunItems")
@pytest.mark.parametrize("drift", ["none", "url", "query", "header", "assertion", "timeout"])
async def test_reviewed_api_contract_is_frozen_before_the_original_queue(formal_harness, tmp_path, drift):
    h = formal_harness
    plan = matrix_plan()
    plan.cases = [CompatibilityCase.model_validate(api_case(case_id=key)) for key in ("launch", "navigation")]
    async with compatibility_case(h, plan) as formal:
        changed = plan.model_copy(deep=True)
        task = changed.cases[0].api_task
        if drift == "url":
            task.full_url = "http://127.0.0.1:1/different"
        elif drift == "query":
            task.request_query["version"] = "new"
        elif drift == "header":
            task.request_headers["X-Contract"] = "different"
        elif drift == "assertion":
            task.assertions[0].expected = 503
        elif drift == "timeout":
            task.timeout_seconds = 10
        arguments = {"action": "execute_approved_plan", "plan": changed.model_dump(mode="json"),
            "selected_case_ids": ["launch"], "selected_environment_ids": ["chrome"]}
        queue = CompatibilityRunnerService(settings=settings_for(tmp_path))
        runtime = CompatibilityTestingModeRuntime(runner_service=queue)
        tc = execution_context(h, formal, arguments)
        result = await runtime.handle(arguments, tc)
        if drift == "none":
            assert result["status"] == "partial" and result["phase"] == "dispatching"
            restored = CompatibilityRunnerService(settings=settings_for(tmp_path))
            queued, = await restored.list_tasks()
            call, = queued.mode_calls
            assert call["arguments"]["task"] == plan.cases[0].api_task.model_dump(mode="json")
            assert queued.metadata["cases"] == [plan.cases[0].model_dump(mode="json")]
        else:
            assert result["error"] == "fixed_compatibility_plan_mismatch"
            assert tc.non_execution.reason == "fixed_compatibility_plan_mismatch"
            assert await queue.list_tasks() == [] and not queue._state_path.exists()
        assert await formal.env.cases.get_version(formal.version.id) == formal.version
        assert (await formal.store.get_item(formal.item.id)).status == "running"


@pytest.fixture
def target():
    requests = []
    status = [200]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            requests.append(self.path)
            body = json.dumps({"health": "ready" if status[0] == 200 else "unavailable"}).encode()
            self.send_response(status[0])
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/reviewed", requests, status
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


@pytest.mark.parametrize("response_status", [200, 503])
def test_original_bridge_executes_fixed_api_request_and_keeps_native_job_evidence(tmp_path, target, response_status):
    url, requests, status = target
    status[0] = response_status
    plan = matrix_plan()
    plan.cases = [CompatibilityCase.model_validate(api_case(url))]
    dispatch = CompatibilityRunnerDispatcher().build_dispatch_plan(plan=plan, selected_environment_ids=["chrome"])
    # The API response proves this request, never a browser/OS environment.
    assert len(dispatch.tasks[0].mode_calls) == 1
    settings = settings_for(tmp_path)
    queue = CompatibilityRunnerService(settings=settings)
    asyncio.run(queue.enqueue_dispatch_plan(dispatch))
    jobs = ToolJobService(InMemoryToolJobStore())
    app = FastAPI()
    app.state.compatibility_runner_service = queue
    app.state.tool_registry = ToolRegistry()
    app.state.tool_runtime_service = ToolRuntimeService(tool_job_service=jobs, compatibility_runner_service=queue)
    app.include_router(router, prefix="/api/v1")
    prefix = "/api/v1/compatibility"
    with TestClient(app) as http:
        assert http.post(f"{prefix}/runners/register", json={"runner_id": "api-contract",
            "capabilities": ["local_browser", "chrome"], "metadata": {"assignment_fencing_version": 1},
        }).status_code == 200
        polled = http.post(f"{prefix}/runners/api-contract/tasks/poll")
        assert polled.status_code == 200
        task, = polled.json()["tasks"]
        endpoint = f'{prefix}/runners/api-contract/tasks/{task["task_id"]}/mode-calls'
        params = {"assignment_id": task["metadata"]["assignment_id"]}
        response = http.post(f"{endpoint}/execute", params=params)
        assert response.status_code == 200, response.text
        record, = response.json()["mode_call_results"]
        assert requests == ["/reviewed"]
        result = record["output"]["task_result"]
        assert result["response_status"] == response_status
        assert result["status"] == ("completed" if response_status == 200 else "failed")
        assert result["request_outcome"] == "completed" and result["attempts"] == 1
        assert len(result["check_results"]) == 2
        assert all(check["passed"] is (response_status == 200) for check in result["check_results"])
        observation = result["execution_checkpoint"][HTTP_OBSERVATION_KEY]
        assert observation["acquisition"] == "network"
        assert observation["hops"][-1]["status_code"] == response_status
        saved = asyncio.run(jobs.get_job(record["job_id"]))
        assert saved.output_payload["task_result"] == result
        assert saved.input_payload == task["mode_calls"][0]["arguments"]
        reference = saved.metadata["compatibility_mode_execution"]
        assert reference["task_id"] == task["task_id"] and saved.metadata["compatibility_mode_call_index"] == 0
        before = queue._state_path.read_bytes(), deepcopy(asyncio.run(jobs.get_job_detail(saved.id)))
        query = http.get(f"{endpoint}/execution", params=params)
        assert query.status_code == 200 and query.json()["status"] == "available"
        evidence = query.json()["evidence"]
        assert evidence["response"] == response.json() and evidence["reference"] == reference
        assert http.post(f"{endpoint}/execute", params=params).status_code == 409
        assert (queue._state_path.read_bytes(), asyncio.run(jobs.get_job_detail(saved.id))) == before
        assert requests == ["/reviewed"]
        report = asyncio.run(queue.build_report())
        assert report.adjudication_status == "not_assessed" and report.pass_rate == 0
        (tmp_path / "native-api-evidence.json").write_text(json.dumps({
            "request_paths": requests, "response_status": response_status, "plan": plan.model_dump(mode="json"),
            "job": saved.model_dump(mode="json"), "bridge": evidence, "report": report.model_dump(mode="json"),
        }, indent=2), encoding="utf-8")
