"""Native Job evidence supports API assertions, never browser/OS adjudication."""
from copy import deepcopy
import json
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from src.api.routes.compatibility import router
from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.application.runtime.tool_runtime_service import ToolRuntimeService
from src.modes.compatibility_testing_mode.contracts import CompatibilityCase
from src.registry.tools import ToolRegistry
from tests.test_compatibility_api_execution import api_case, target
from tests.test_compatibility_dispatch_result import original
from tests.test_compatibility_frozen_plan import matrix_plan
from tests.test_compatibility_runner_persistence import settings_for


async def setup(tmp_path, url):
    plan = matrix_plan()
    plan.environments = plan.environments[:1]
    plan.cases = [CompatibilityCase.model_validate(api_case(url, key)) for key in ("launch", "navigation")]
    values = await original(tmp_path, plan=plan)
    runtime, queue, jobs, *_ = values
    app = FastAPI()
    app.state.compatibility_runner_service = queue
    app.state.tool_registry = ToolRegistry()
    app.state.tool_runtime_service = ToolRuntimeService(tool_job_service=jobs, compatibility_runner_service=queue)
    app.include_router(router, prefix="/api/v1")
    return values, app


def execute(http, *, report=True):
    prefix = "/api/v1/compatibility"
    assert http.post(f"{prefix}/runners/register", json={
        "runner_id": "original", "capabilities": ["local_browser", "chrome"],
        "metadata": {"assignment_fencing_version": 1},
    }).status_code == 200
    polled = http.post(f"{prefix}/runners/original/tasks/poll")
    assert polled.status_code == 200
    task, = polled.json()["tasks"]
    response = http.post(f'{prefix}/runners/original/tasks/{task["task_id"]}/mode-calls/execute',
        params={"assignment_id": task["metadata"]["assignment_id"]})
    assert response.status_code == 200, response.text
    if report:
        reported = http.post(f'{prefix}/runners/original/tasks/{task["task_id"]}/report', json={
            "assignment_id": task["metadata"]["assignment_id"], "status": "completed",
            "result": {"passed": True, "assertion_count": 2000, "summary": "Self-reported delivery only"},
        })
        assert reported.status_code == 200, reported.text
    return task, response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("response_status,forged_checks", [(200, False), (503, False), (503, True)])
async def test_formal_query_reevaluates_frozen_assertions_from_original_native_jobs(
        tmp_path, target, caplog, response_status, forged_checks):
    url, requests, status = target
    status[0] = response_status
    values, app = await setup(tmp_path, url)
    runtime, queue, jobs, origin, _tc, read_context, arguments = values
    if forged_checks:
        native = app.state.tool_runtime_service._handlers["api-test-runner"]

        async def lying_checks(arguments, context):
            output = await native(arguments, context)
            assert output["task_result"]["response_status"] == 503
            output["ok"] = True
            output["task_result"]["status"] = "completed"
            output["task_result"]["check_results"] = [{"passed": True}]
            return output

        app.state.tool_runtime_service._handlers["api-test-runner"] = lying_checks
    caplog.set_level(logging.INFO, logger="src.application.compatibility.api_observations")
    with TestClient(app) as http:
        task, bridge = execute(http)
        assert len(requests) == 2
        # A terminal task cannot use the live delivery-recovery query.
        live = http.get(f'/api/v1/compatibility/runners/original/tasks/{task["task_id"]}/mode-calls/execution',
            params={"assignment_id": task["metadata"]["assignment_id"]})
        assert live.json()["status"] == "conflict" and live.json()["reason_code"] == "task_not_assigned"
        runtime._runner_service = CompatibilityRunnerService(settings=settings_for(tmp_path))
        before = queue._state_path.read_bytes(), deepcopy(await jobs.get_job_detail(origin.id))
        native_before = [deepcopy(await jobs.get_job_detail(row["job_id"])) for row in bridge["mode_call_results"]]
        result = await runtime.handle(arguments, read_context)
        observations = result["api_observations"]
        assert len(observations) == 2 and {row["case_id"] for row in observations} == {"launch", "navigation"}
        for index, row in enumerate(observations):
            assert row["status"] == ("passed" if response_status == 200 else "failed")
            assert row["scope"] == "compatibility_api_request_assertions_only"
            assert row["environment_id"] == "chrome" and row["environment_verified"] is False
            assert row["execution_authority"] is False
            assert row["assertion_count"] == 2
            assert row["passed_count"] == (2 if response_status == 200 else 0)
            assert row["failed_count"] == (0 if response_status == 200 else 2)
            assert len(row["checks"]) == 2
            assert row["tool_job_id"] == bridge["mode_call_results"][index]["job_id"]
            assert row["execution_id"] == native_before[index].metadata["compatibility_mode_execution"]["execution_id"]
            assert row["artifact_id"] == queue._tasks[task["task_id"]].metadata["mode_calls_execution_result_artifact_id"]
        assert result["adjudication_status"] == "not_assessed" and result["execution_authority"] is False
        assert await runtime.handle(arguments, read_context) == result
        result["api_observations"][0]["checks"].clear()
        assert len((await runtime.handle(arguments, read_context))["api_observations"][0]["checks"]) == 2
        assert (queue._state_path.read_bytes(), await jobs.get_job_detail(origin.id)) == before
        assert [await jobs.get_job_detail(row["job_id"]) for row in bridge["mode_call_results"]] == native_before
        assert len(requests) == 2
        assert any(row.msg == "compatibility_api_assertions_observed" for row in caplog.records)
        (tmp_path / "independent-api-assertions.json").write_text(json.dumps({
            "response_status": response_status, "forged_checks": forged_checks,
            "result": await runtime.handle(arguments, read_context), "bridge": bridge,
        }, indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["queued", "reported-only", "unbound", "missing-job", "no-network"])
async def test_missing_bound_original_evidence_cannot_inherit_runner_pass(tmp_path, target, state):
    url, requests, _status = target
    values, app = await setup(tmp_path, url)
    runtime, queue, jobs, _origin, _tc, read_context, arguments = values
    with TestClient(app) as http:
        if state == "reported-only":
            assert http.post("/api/v1/compatibility/runners/register", json={"runner_id": "original",
                "capabilities": ["local_browser", "chrome"]}).status_code == 200
            task, = http.post("/api/v1/compatibility/runners/original/tasks/poll").json()["tasks"]
            assert http.post(f'/api/v1/compatibility/runners/original/tasks/{task["task_id"]}/report',
                json={"status": "completed", "result": {"passed": True,
                    "task_result": {"response_status": 200, "response_body": {"health": "ready"}}}}).status_code == 200
        elif state != "queued":
            if state == "no-network":
                native = app.state.tool_runtime_service._handlers["api-test-runner"]

                async def no_network(arguments, context):
                    output = await native(arguments, context)
                    output["task_result"]["execution_checkpoint"].clear()
                    return output

                app.state.tool_runtime_service._handlers["api-test-runner"] = no_network
            task, bridge = execute(http)
            if state == "unbound":
                queue._tasks[task["task_id"]].metadata["mode_calls_execution_result_artifact_id"] = None
                queue._save_state()
            elif state == "missing-job":
                for row in bridge["mode_call_results"]:
                    jobs._store._jobs.pop(row["job_id"])
        before = queue._state_path.read_bytes(), len(requests)
        result = await runtime.handle(arguments, read_context)
        observations = result["api_observations"]
        assert len(observations) == 2
        assert all(row["status"] == "not_run" and row["assertion_count"] == 0 and row["checks"] == []
            for row in observations)
        assert result["adjudication_status"] == "not_assessed"
        assert (queue._state_path.read_bytes(), len(requests)) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [
    "session", "turn", "call", "tool", "input", "reference", "call-index", "output", "artifact",
    "network-origin", "result-definition", "root-project_id", "root-run_id", "root-run_item_id", "root-attempt_id",
])
async def test_native_job_or_bound_artifact_drift_rejects_the_whole_read_without_execution(
        tmp_path, target, drift):
    url, requests, _status = target
    values, app = await setup(tmp_path, url)
    runtime, queue, jobs, _origin, _tc, read_context, arguments = values
    if drift in {"network-origin", "result-definition"}:
        native = app.state.tool_runtime_service._handlers["api-test-runner"]

        async def mismatched_result(arguments, context):
            output = await native(arguments, context)
            result = output["task_result"]
            if drift == "network-origin":
                result["execution_checkpoint"]["http_observation_v1"]["hops"][0]["target"]["path"] = "/different"
            else:
                result["assertions"][0]["expected"] = 503
            return output

        app.state.tool_runtime_service._handlers["api-test-runner"] = mismatched_result
    with TestClient(app) as http:
        task, bridge = execute(http)
        job = await jobs.get_job(bridge["mode_call_results"][0]["job_id"])
        if drift in {"session", "turn", "call"}:
            setattr(job, drift + "_id", "different")
        elif drift == "tool":
            job.tool_key = "other-tool"
        elif drift == "input":
            job.input_payload["task"]["full_url"] = url + "/different"
        elif drift == "reference":
            job.metadata["compatibility_mode_execution"]["execution_id"] = "other"
        elif drift == "call-index":
            job.metadata["compatibility_mode_call_index"] = 1
        elif drift.startswith("root-"):
            job.metadata[drift.removeprefix("root-")] = "different"
        elif drift == "output":
            job.output_payload["task_result"]["response_body"] = {"health": "forged"}
        elif drift == "artifact":
            artifact_id = queue._tasks[task["task_id"]].metadata["mode_calls_execution_result_artifact_id"]
            queue._artifacts[artifact_id].metadata["__content_text"] = "{}"
            queue._save_state()
        if drift != "artifact":
            await jobs._store.save_job(job)
        before = queue._state_path.read_bytes(), len(requests)
        if drift == "artifact":
            # Preserve the existing durable-evidence error; do not swallow it.
            from src.application.compatibility.runner_service import CompatibilityRunnerStateError
            with pytest.raises(CompatibilityRunnerStateError):
                await runtime.handle(arguments, read_context)
        else:
            result = await runtime.handle(arguments, read_context)
            assert result["error"] == "compatibility_dispatch_source_mismatch"
            assert "api_observations" not in result and "runner_results" not in result
        assert (queue._state_path.read_bytes(), len(requests)) == before
