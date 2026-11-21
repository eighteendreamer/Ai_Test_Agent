"""Cross-engine matrices retain every fixed case and original native fact."""
from copy import deepcopy
import json
import os
from pathlib import Path

import playwright
import pytest

from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.application.runtime.tool_job_service import ToolJobService
from src.modes.compatibility_testing_mode.contracts import CompatibilityCase, CompatibilityPlan
from src.modes.compatibility_testing_mode.runtime import CompatibilityTestingModeRuntime
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.browser_task import BrowserTaskDefinition
from tests.test_compatibility_browser_observations import browser_source, original_pg_jobs
from tests.test_compatibility_runner_persistence import settings_for
from tests.test_native_browser_task import harness, page_target, native_task, cleanup_original


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS") != "1",
        reason="requires fixed Chromium/Firefox, real PG/Redis and owned loopback"),
]


def extend_matrix(plan):
    manifest = json.loads((Path(playwright.__file__).parent / "driver/package/browsers.json")
        .read_text(encoding="utf-8"))
    versions = {row["name"]: row["browserVersion"] for row in manifest["browsers"]
        if row["name"] in {"chromium", "firefox"}}
    plan.environments[0].browser_version = versions["chromium"]
    plan.environments.append(plan.environments[0].model_copy(deep=True, update={
        "environment_id": "firefox", "name": "Fixed Firefox", "browser": "firefox",
        "browser_version": versions["firefox"], "viewport": "900x600",
    }))
    task = native_task(plan.cases[0].browser_task.target_url, marker="  second reviewed  ")
    task["task_id"] = "navigation"
    plan.cases.append(CompatibilityCase(case_id="navigation", name="Second frozen page task",
        browser_task=BrowserTaskDefinition.model_validate(task),
        assertions=[row["description"] for row in task["assertions"]]))


async def deliver_matrix(http, tasks, fault, scenario):
    prefix = "/api/v1/compatibility/runners/matrix"
    bridges = {}
    for task in tasks:
        fault[0] = scenario == "divergent" and task["environment_id"] == "firefox"
        if scenario != "reported-only" or task["environment_id"] != "firefox":
            response = await http.post(f'{prefix}/tasks/{task["task_id"]}/mode-calls/execute',
                params={"assignment_id": task["metadata"]["assignment_id"]})
            assert response.status_code == 200, response.text
            bridge = response.json()
            bridges[task["task_id"]] = bridge
            assert len(bridge["mode_call_results"]) == 2
            assert all(row["status"] == "completed" for row in bridge["mode_call_results"]), bridge
        response = await http.post(f'{prefix}/tasks/{task["task_id"]}/report',
            json={"status": "completed", "assignment_id": task["metadata"]["assignment_id"],
                "result": {"passed": True, "assertion_count": 9000}})
        assert response.status_code == 200, response.text
    return bridges


@pytest.mark.parametrize("scenario", ["passed", "divergent", "reported-only"])
async def test_original_cross_engine_matrix_reads_every_cell_and_keeps_missing_native_facts(
        harness, tmp_path, page_target, scenario):
    url, requests, fault = page_target
    async with browser_source(harness, tmp_path, url, plan_transform=extend_matrix) as (values, http):
        _runtime, queue, jobs, origin, _tc, context, arguments = values
        plan = CompatibilityPlan.model_validate(origin.input_payload["plan"])
        frozen = plan.model_dump(mode="json")
        versions = {env.browser: env.browser_version for env in plan.environments}
        registered = await http.post("/api/v1/compatibility/runners/register", json={
            "runner_id": "matrix", "capabilities": ["local_browser", "chromium", "firefox"],
            "max_parallel": 2, "metadata": {"assignment_fencing_version": 1,
                "browser_versions": versions}})
        assert registered.status_code == 200, registered.text
        polled = await http.post("/api/v1/compatibility/runners/matrix/tasks/poll", params={"limit": 2})
        assert polled.status_code == 200, polled.text
        tasks = polled.json()["tasks"]
        assert len(tasks) == 2 and {task["environment_id"] for task in tasks} == {"chrome", "firefox"}
        assert all(task["case_ids"] == ["launch", "navigation"] for task in tasks)
        assert all(len(task["mode_calls"]) == 2 for task in tasks)
        async with original_pg_jobs(harness, jobs) as pg_settings:
            bridges = await deliver_matrix(http, tasks, fault, scenario)
            fresh = ToolJobService(PostgresToolJobStore(pg_settings))
            native_ids = [row["job_id"] for bridge in bridges.values() for row in bridge["mode_call_results"]]
            assert len(native_ids) == len(set(native_ids)) == (2 if scenario == "reported-only" else 4)
            native_jobs = [await fresh.get_job(job_id) for job_id in native_ids]
            ids = [origin.id, *native_ids]
            before = queue._state_path.read_bytes(), [await fresh.get_job_detail(key) for key in ids], list(requests)
            runtime = CompatibilityTestingModeRuntime(
                runner_service=CompatibilityRunnerService(settings=settings_for(tmp_path)), tool_job_service=fresh)
            observed = await runtime.handle(arguments, context)
            matrix = observed["matrix_adjudication"]
            assert observed["runner_terminal"] is True
            assert matrix["selected_case_ids"] == ["launch", "navigation"]
            assert matrix["selected_environment_ids"] == ["chrome", "firefox"]
            assert [(cell["environment_id"], cell["case_id"]) for cell in matrix["cells"]] == [
                ("chrome", "launch"), ("chrome", "navigation"),
                ("firefox", "launch"), ("firefox", "navigation")]
            rows = observed["browser_observations"]
            assert len(rows) == 4
            for row in rows:
                missing = scenario == "reported-only" and row["environment_id"] == "firefox"
                broken = scenario == "divergent" and row["environment_id"] == "firefox"
                cell = next(cell for cell in matrix["cells"]
                    if (cell["environment_id"], cell["case_id"]) == (row["environment_id"], row["case_id"]))
                if missing:
                    assert row["status"] == cell["status"] == "not_run"
                    assert row["assertion_count"] == 0 and row["checks"] == []
                    assert row["environment_verified"] is cell["environment_verified"] is False
                    assert "tool_job_id" not in row
                    continue
                assert row["status"] == cell["status"] == ("failed" if broken else "passed")
                assert row["assertion_count"] == 3 and row["passed_count"] == (2 if broken else 3)
                assert row["failed_count"] == (1 if broken else 0)
                assert row["checks"][0]["actual"] == (0 if broken else 1)
                assert row["checks"][1]["actual"] == (
                    "  reviewed  " if row["case_id"] == "launch" else "  second reviewed  ")
                assert row["checks"][2]["actual"] == {"flag": False, "zero": 0, "empty": None}
                assert row["environment_verified"] is cell["environment_verified"] is True
                environment = next(env for env in plan.environments if env.environment_id == row["environment_id"])
                assert row["browser_environment"]["browser_type"] == environment.browser
                assert row["browser_environment"]["browser_version"] == environment.browser_version
                assert all(check["status"] == "passed" for check in row["environment_checks"])
                native = next(job for job in native_jobs if job.id == row["tool_job_id"])
                assert native.output_payload["task_result"]["browser_environment"] == row["browser_environment"]
                assert native.input_payload["task"] == next(
                    case.browser_task.model_dump(mode="json") for case in plan.cases if case.case_id == row["case_id"])
                assert native.metadata["compatibility_mode_call_index"] == (
                    0 if row["case_id"] == "launch" else 1)
                assert native.artifact_count == len(await fresh.list_artifacts(tool_job_id=native.id)) == 6
                assert cell["components"]["browser"] == row
            report = observed["report_markdown"]
            assert "要求 cell：4" in report and "已选环境：2" in report and "已选用例：2" in report
            assert "9000" not in report
            if scenario == "reported-only":
                assert matrix["adjudication_status"] == "not_assessed" and matrix["status"] == "not_run"
                assert matrix["assertion_count"] == matrix["passed_count"] == matrix["failed_count"] == 0
                assert matrix["actual"] is None
                assert "矩阵结论：未裁决" in report and "断言通过：未裁决" in report
            else:
                assert matrix["adjudication_status"] == "assessed"
                assert matrix["status"] == ("failed" if scenario == "divergent" else "passed")
                assert matrix["assertion_count"] == 12
                assert matrix["passed_count"] == (10 if scenario == "divergent" else 12)
                assert matrix["failed_count"] == (2 if scenario == "divergent" else 0)
                assert matrix["pass_rate"] == (83.33 if scenario == "divergent" else 100)
                assert f'矩阵结论：{"失败" if scenario == "divergent" else "通过"}' in report
            assert await runtime.handle(arguments, context) == observed
            saved = deepcopy(observed)
            observed["browser_observations"][0]["checks"].clear()
            assert await runtime.handle(arguments, context) == saved
            observed = saved
            assert (queue._state_path.read_bytes(), [await fresh.get_job_detail(key) for key in ids],
                list(requests)) == before
            allocations, cleanups = [], []
            for native in native_jobs:
                allocation_id = native.output_payload["task_result"]["browser_environment"]["allocation"]["allocation_id"]
                [allocation] = (await harness.allocations.get_many([allocation_id], namespace=harness.prefix)).values()
                assert allocation["process_scope"]["state"] == "closed"
                assert allocation["process_scope"]["closure"]["active_processes"] == 0
                cleanup = cleanup_original(harness, "task_cleanup_" + allocation["lease_record"]["lease_token"])
                assert cleanup["status"] == "completed"
                allocations.append(allocation["process_scope"])
                cleanups.append(cleanup)
            assert len({job.output_payload["task_result"]["session_name"] for job in native_jobs}) == len(native_jobs)
            assert requests.count("/") == len(native_jobs)
            assert not await harness.manager.usage_snapshot()
            assert plan.model_dump(mode="json") == frozen
            repolled = await http.post("/api/v1/compatibility/runners/matrix/tasks/poll")
            assert repolled.status_code == 200, repolled.text
            assert repolled.json()["tasks"] == []
            (tmp_path / "cross-engine-matrix.json").write_text(json.dumps({
                "scenario": scenario, "plan": frozen, "tasks": tasks, "bridges": bridges,
                "origin": (await fresh.get_job(origin.id)).model_dump(mode="json"),
                "native_jobs": [job.model_dump(mode="json") for job in native_jobs],
                "observed": observed, "allocation_scopes": allocations, "cleanup_originals": cleanups,
                "requests": requests,
            }, indent=2), encoding="utf-8")
