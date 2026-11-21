"""Original native page facts are reevaluated after delivery, without execution."""
from contextlib import asynccontextmanager
import json
import os
from uuid import uuid4

from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
import pytest

from src.api.routes.compatibility import router
from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.application.runtime.tool_runtime_service import ToolRuntimeService
from src.registry.tools import ToolRegistry
from src.runtime.browser_resource_manager import BrowserResourceManager
from tests.test_native_browser_task import harness, page_target, native_task, cleanup_original
from tests.test_compatibility_browser_execution import browser_plan
from tests.test_compatibility_dispatch_result import original
from tests.test_compatibility_runner_persistence import settings_for
from src.schemas.browser_task import BrowserTaskDefinition
from src.modes.compatibility_testing_mode.contracts import CompatibilityPlan
from src.application.runtime.tool_job_service import ToolJobService
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_live_postgres_concurrency import _drop_tables

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS") != "1",
    reason="requires leased Chromium, PG/Redis and owned loopback page")]


@asynccontextmanager
async def browser_source(h, tmp_path, url, *, transform=None, environment_requirements=None,
        plan_transform=None, fixed_selection=None):
    plan = browser_plan(url)
    plan.environments = plan.environments[:1]
    plan.cases = plan.cases[:1]
    for key, value in (environment_requirements or {}).items():
        setattr(plan.environments[0], key, value)
    task = native_task(url)
    task["task_id"] = "launch"
    plan.cases[0].browser_task = BrowserTaskDefinition.model_validate(task)
    plan.cases[0].assertions = [row["description"] for row in task["assertions"]]
    if plan_transform is not None:
        plan_transform(plan)
    values = await original(tmp_path, plan=plan, fixed_selection=fixed_selection)
    runtime, queue, jobs, *_ = values
    mcp = h.service()
    mcp._playwright_cli._artifact_root = mcp._artifact_root
    tools = ToolRuntimeService(settings=h.settings, tool_job_service=jobs,
        mcp_runtime_service=mcp, compatibility_runner_service=queue)
    if transform is not None:
        native = tools._handlers["browser-control"]
        async def transformed(arguments, context):
            output = await native(arguments, context)
            # Drift is injected into completed page evidence only; startup and
            # lease failures must reach the original Job/Runner observation.
            if output["status"] == "completed":
                transform(output)
            return output
        tools._handlers["browser-control"] = transformed
    app = FastAPI()
    app.state.compatibility_runner_service, app.state.tool_runtime_service = queue, tools
    app.state.tool_registry = ToolRegistry()
    app.include_router(router, prefix="/api/v1")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        yield values, http


async def execute_browser(http, *, execute=True, report=True, claimed_os="", claimed_devices=(),
        expected_call_status="completed"):
    prefix = "/api/v1/compatibility"
    registered = await http.post(f"{prefix}/runners/register", json={"runner_id": "original",
        "os": claimed_os, "devices": list(claimed_devices),
        "capabilities": ["local_browser", "chromium"], "metadata": {"assignment_fencing_version": 1}})
    assert registered.status_code == 200, registered.text
    polled = await http.post(f"{prefix}/runners/original/tasks/poll")
    assert polled.status_code == 200
    [task] = polled.json()["tasks"]
    bridge = None
    if execute:
        response = await http.post(f'{prefix}/runners/original/tasks/{task["task_id"]}/mode-calls/execute',
            params={"assignment_id": task["metadata"]["assignment_id"]})
        assert response.status_code == 200, response.text
        bridge = response.json()
        assert bridge["mode_call_results"][0]["status"] == expected_call_status, bridge
    if report:
        response = await http.post(f'{prefix}/runners/original/tasks/{task["task_id"]}/report',
            json={"status": "completed", "assignment_id": task["metadata"]["assignment_id"],
                "result": {"passed": True, "assertion_count": 2000}})
        assert response.status_code == 200, response.text
    return task, bridge


async def test_fixture_preserves_original_startup_lease_loss_before_mutating_page_evidence(
        harness, tmp_path, page_target, monkeypatch):
    url, requests, _ = page_target
    admitted = []
    original_acquire = BrowserResourceManager.acquire

    async def retire_at_admission(manager, *args, **kwargs):
        allocation = await original_acquire(manager, *args, **kwargs)
        admitted.append(allocation)
        assert await harness.manager.retire(allocation.lease)
        return allocation

    def drift(output):
        output["task_result"]["observations"][0]["allocation_id"] = "drifted-allocation"

    monkeypatch.setattr(BrowserResourceManager, "acquire", retire_at_admission)
    async with browser_source(harness, tmp_path, url, transform=drift) as (values, http):
        runtime, queue, jobs, _origin, _tc, context, arguments = values
        task, bridge = await execute_browser(http, expected_call_status="waiting_resource")
        assert bridge["status"] == "partial" and bridge["ok"] is False
        [call] = bridge["mode_call_results"]
        assert call["output"]["status"] == "waiting_resource"
        assert call["output"]["waiting_reason"] == "browser_lease_lost"
        assert "task_result" not in call["output"] and "error" not in call["output"]
        [allocation] = admitted
        native = await jobs.get_job(call["job_id"])
        assert native.status.value == "waiting_resource" and native.output_payload == {}
        assert native.metadata["output_payload"]["waiting_reason"] == "browser_lease_lost"
        assert await jobs.list_artifacts(tool_job_id=native.id) == []
        saved = queue._tasks[task["task_id"]]
        assert saved.status == "completed" and saved.result["passed"] is True
        before = queue._state_path.read_bytes(), await jobs.get_job_detail(native.id)
        output = await runtime.handle(arguments, context)
        assert output["status"] == "partial" and output["runner_terminal"] is True, output
        [observed] = output["browser_observations"]
        assert observed["status"] == "not_run" and observed["environment_verified"] is False
        assert observed["checks"] == [] and output["adjudication_status"] == "not_assessed"
        assert observed["reason"] == "native_browser_job_unsettled" and observed["tool_job_id"] == native.id
        assert observed["artifact_id"] == saved.metadata["mode_calls_execution_result_artifact_id"]
        assert output["matrix_adjudication"]["actual"] is None
        assert "矩阵结论：未裁决" in output["report_markdown"]
        assert (queue._state_path.read_bytes(), await jobs.get_job_detail(native.id)) == before
        for drift in ("reason", "scope", "terminal-output"):
            changed = native.model_copy(deep=True)
            if drift == "reason":
                changed.metadata["output_payload"]["waiting_reason"] = "another-reason"
            elif drift == "scope":
                changed.metadata["compatibility_mode_execution"]["execution_id"] = "other-execution"
            else:
                changed.output_payload = {"status": "completed"}
            await jobs._store.save_job(changed)
            rejected = await runtime.handle(arguments, context)
            assert rejected["error"] == "compatibility_dispatch_source_mismatch"
            assert "browser_observations" not in rejected and "matrix_adjudication" not in rejected
        await jobs._store.save_job(native.model_copy(deep=True))
        restored = await jobs.get_job_detail(native.id)
        assert restored.model_copy(update={"updated_at": before[1].updated_at}) == before[1]
        assert await runtime.handle(arguments, context) == output
        assert (queue._state_path.read_bytes(), await jobs.get_job_detail(native.id)) == (before[0], restored)
        assert requests == []
        cleanup = cleanup_original(harness, "task_cleanup_" + allocation.lease.lease_token)
        assert cleanup["status"] == "completed"
        assert not await harness.manager.usage_snapshot()
        (tmp_path / "browser-original-startup-loss.json").write_text(json.dumps({
            "bridge": bridge, "native": native.model_dump(mode="json"), "observed": output,
            "cleanup_original": cleanup, "requests": requests,
        }, indent=2), encoding="utf-8")


@pytest.mark.parametrize("broken,forged", [(False, False), (True, False), (True, True)])
async def test_formal_query_reevaluates_real_browser_values_and_same_native_environment(
        harness, tmp_path, page_target, broken, forged):
    url, requests, fault = page_target
    fault[0] = broken
    def transform(output):
        if forged:
            output["ok"] = True
            output["task_result"].update(status="passed", checks=[{"passed": True}],
                assertion_count=9000, passed_count=9000, failed_count=0)
    async with browser_source(harness, tmp_path, url, transform=transform) as (values, http):
        runtime, queue, jobs, origin, _tc, context, arguments = values
        task, bridge = await execute_browser(http)
        [record] = bridge["mode_call_results"]
        native = await jobs.get_job(record["job_id"])
        runtime._runner_service = CompatibilityRunnerService(settings=settings_for(tmp_path))
        before = queue._state_path.read_bytes(), await jobs.get_job_detail(origin.id), await jobs.get_job_detail(native.id)
        observed = await runtime.handle(arguments, context)
        [row] = observed["browser_observations"]
        assert row["status"] == ("failed" if broken else "passed")
        assert row["assertion_count"] == 3 and row["passed_count"] == (2 if broken else 3)
        assert row["failed_count"] == (1 if broken else 0)
        assert row["checks"][0]["actual"] == (0 if broken else 1)
        assert row["checks"][1]["actual"] == "  reviewed  "
        assert row["checks"][2]["actual"] == {"flag": False, "zero": 0, "empty": None}
        assert row["scope"] == "compatibility_native_browser_assertions_only"
        assert row["execution_authority"] is False
        assert row["environment_status"] == "matched" and row["environment_verified"] is True
        assert all(check["status"] == "passed" for check in row["environment_checks"])
        assert row["browser_environment"] == native.output_payload["task_result"]["browser_environment"]
        assert row["tool_job_id"] == native.id and row["task_id"] == task["task_id"]
        assert row["artifact_id"] == queue._tasks[task["task_id"]].metadata["mode_calls_execution_result_artifact_id"]
        assert row["execution_id"] == native.metadata["compatibility_mode_execution"]["execution_id"]
        assert observed["adjudication_status"] == "assessed"
        assert observed["matrix_adjudication"]["status"] == ("failed" if broken else "passed")
        report = observed["report_markdown"]
        assert f'矩阵结论：{"失败" if broken else "通过"}' in report
        assert f'断言通过：{2 if broken else 3} / 3' in report
        assert "要求 cell：1" in report and native.id in report
        assert "9000" not in report
        assert await runtime.handle(arguments, context) == observed
        observed["browser_observations"][0]["checks"].clear()
        assert len((await runtime.handle(arguments, context))["browser_observations"][0]["checks"]) == 3
        assert (queue._state_path.read_bytes(), await jobs.get_job_detail(origin.id), await jobs.get_job_detail(native.id)) == before
        assert requests.count("/") == 1
        result = native.output_payload["task_result"]
        allocation_id = result["browser_environment"]["allocation"]["allocation_id"]
        [allocation] = (await harness.allocations.get_many([allocation_id], namespace=harness.prefix)).values()
        assert allocation["process_scope"]["state"] == "closed"
        assert allocation["process_scope"]["closure"]["active_processes"] == 0
        (tmp_path / "independent-browser-evidence.json").write_text(json.dumps({
            "broken": broken, "forged": forged, "observed": await runtime.handle(arguments, context),
            "job": native.model_dump(mode="json"), "bridge": bridge,
            "allocation_scope": allocation["process_scope"],
            "cleanup_original": cleanup_original(harness, "task_cleanup_" + allocation["lease_record"]["lease_token"]),
        }, indent=2), encoding="utf-8")


@pytest.mark.parametrize("state", ["queued", "reported-only", "unbound", "missing-job", "no-environment", "no-allocation"])
async def test_missing_native_browser_material_never_inherits_runner_pass(harness, tmp_path, page_target, state):
    url, requests, _ = page_target
    def transform(output):
        if state == "no-environment":
            output["task_result"].pop("browser_environment")
        elif state == "no-allocation":
            output["task_result"]["browser_environment"]["allocation"] = None
    async with browser_source(harness, tmp_path, url, transform=transform) as (values, http):
        runtime, queue, jobs, _origin, _tc, context, arguments = values
        if state != "queued":
            task, bridge = await execute_browser(http, execute=state != "reported-only")
            if state == "unbound":
                queue._tasks[task["task_id"]].metadata["mode_calls_execution_result_artifact_id"] = None
                queue._save_state()
            elif state == "missing-job":
                jobs._store._jobs.pop(bridge["mode_call_results"][0]["job_id"])
        before = queue._state_path.read_bytes(), len(requests)
        observed = await runtime.handle(arguments, context)
        [row] = observed["browser_observations"]
        assert row["status"] == "not_run" and row["checks"] == [] and row["assertion_count"] == 0
        assert row["environment_verified"] is False and row["environment_status"] == "unverifiable"
        assert observed["adjudication_status"] == "not_assessed"
        assert (queue._state_path.read_bytes(), len(requests)) == before


@pytest.mark.parametrize("drift", ["job-project", "job-session", "job-turn", "job-call", "job-input", "job-output",
    "observation-session", "observation-allocation", "environment-session", "result-definition", "observation-count",
    "artifact-missing", "artifact-owner", "index-bool", "observation-page", "environment-authority", "record-binding", "call-index",
    "environment-marker-missing"])
async def test_browser_scope_or_definition_drift_rejects_the_whole_read(harness, tmp_path, page_target, drift):
    url, requests, _ = page_target
    def transform(output):
        result = output["task_result"]
        if drift == "observation-session":
            result["observations"][0]["session_name"] = "other-session"
        elif drift == "observation-allocation":
            result["observations"][0]["allocation_id"] = "other-allocation"
        elif drift == "environment-session":
            result["browser_environment"]["session_name"] = "other-session"
        elif drift == "result-definition":
            result["definition"]["assertions"][0]["expected"] = 2
        elif drift == "observation-count":
            result["observations"].pop()
        elif drift == "index-bool":
            result["observations"][1]["index"] = True
        elif drift == "observation-page":
            result["observations"][0]["page_url"] = url + "other"
        elif drift == "environment-authority":
            result["browser_environment"]["execution_authority"] = True
        elif drift == "environment-marker-missing":
            result["browser_environment"].pop("acquisition")
    async with browser_source(harness, tmp_path, url, transform=transform) as (values, http):
        runtime, queue, jobs, _origin, _tc, context, arguments = values
        _task, bridge = await execute_browser(http)
        native = await jobs.get_job(bridge["mode_call_results"][0]["job_id"])
        if drift == "job-project":
            native.metadata["project_id"] = "other-project"
        elif drift in {"job-session", "job-turn", "job-call"}:
            setattr(native, drift.removeprefix("job-") + "_id", "other")
        elif drift == "job-input":
            native.input_payload["task"]["target_url"] = url + "other"
        elif drift == "job-output":
            native.output_payload["task_result"]["observations"][0]["actual"] = 9000
        elif drift == "record-binding":
            native.metadata["compatibility_mode_execution"]["execution_id"] = "other"
        elif drift == "call-index":
            native.metadata["compatibility_mode_call_index"] = False
        elif drift in {"artifact-missing", "artifact-owner"}:
            [artifact, *_] = await jobs.list_artifacts(tool_job_id=native.id)
            if drift == "artifact-missing":
                jobs._store._artifacts.pop(artifact.id)
            else:
                artifact.session_id = "other-session"
                await jobs._store.save_artifact(artifact)
        await jobs._store.save_job(native)
        before = queue._state_path.read_bytes(), len(requests)
        observed = await runtime.handle(arguments, context)
        assert observed["error"] == "compatibility_dispatch_source_mismatch"
        assert "browser_observations" not in observed and "runner_results" not in observed
        assert (queue._state_path.read_bytes(), len(requests)) == before


@pytest.mark.parametrize("requirement,expected_status", [
    ("os", "mismatched"), ("browser_version", "unverifiable"), ("device", "unverifiable")])
async def test_runner_environment_claims_cannot_replace_native_evidence(harness, tmp_path, page_target, requirement, expected_status):
    import platform

    url, requests, _ = page_target
    required = {"os": "Linux" if platform.system() != "Linux" else "Windows",
        "browser_version": "latest", "device": "Unattested phone"}[requirement]
    async with browser_source(harness, tmp_path, url,
            environment_requirements={requirement: required}) as (values, http):
        runtime, queue, _jobs, _origin, _tc, context, arguments = values
        await execute_browser(http, claimed_os=required if requirement == "os" else "",
            claimed_devices=[required] if requirement == "device" else [])
        before = queue._state_path.read_bytes(), len(requests)
        result = await runtime.handle(arguments, context)
        [row] = result["browser_observations"]
        assert row["status"] == "passed" and row["passed_count"] == row["assertion_count"] == 3
        assert row["environment_status"] == expected_status and row["environment_verified"] is False
        [check] = [check for check in row["environment_checks"] if check["name"] == requirement]
        assert check["status"] == ("failed" if expected_status == "mismatched" else "not_run")
        assert result["adjudication_status"] == "not_assessed"
        assert (queue._state_path.read_bytes(), len(requests)) == before


async def test_registry_declares_independently_read_browser_observations():
    assert "browser_observations" in ToolRegistry().get("compatibility-test-runner").output_schema


@pytest.mark.parametrize("subset", [False, True])
async def test_real_completed_browser_cell_cannot_remove_selected_unavailable_environment(
        harness, tmp_path, page_target, subset):
    url, requests, _ = page_target
    def extend(plan):
        plan.environments.append(plan.environments[0].model_copy(update={
            "environment_id": "fixed-unavailable", "availability": "missing_runner"}))
    selection = {"selected_environment_ids": ["chrome"]} if subset else None
    async with browser_source(harness, tmp_path, url, plan_transform=extend,
            fixed_selection=selection) as (values, http):
        runtime, queue, jobs, origin, _tc, context, arguments = values
        task, bridge = await execute_browser(http)
        observed = await runtime.handle(arguments, context)
        matrix = observed["matrix_adjudication"]
        assert observed["adjudication_status"] == ("assessed" if subset else "not_assessed")
        assert matrix["status"] == ("passed" if subset else "not_run")
        assert [row["environment_id"] for row in matrix["cells"]] == (
            ["chrome"] if subset else ["chrome", "fixed-unavailable"])
        assert matrix["cells"][0]["status"] == "passed"
        assert matrix["cells"][0]["components"]["browser"]["assertion_count"] == 3
        report = observed["report_markdown"]
        assert f'矩阵结论：{"通过" if subset else "未裁决"}' in report
        assert f'要求 cell：{1 if subset else 2}' in report
        if not subset:
            assert matrix["cells"][1]["status"] == "not_run"
            assert matrix["cells"][1]["task_id"] is None and matrix["cells"][1]["components"] == {}
            assert "fixed-unavailable" in report and "断言通过：未裁决" in report
            assert "通过率：未裁决" in report
        before = queue._state_path.read_bytes(), len(requests)
        assert await runtime.handle(arguments, context) == observed
        assert (queue._state_path.read_bytes(), len(requests)) == before
        native = await jobs.get_job(bridge["mode_call_results"][0]["job_id"])
        allocation_id = native.output_payload["task_result"]["browser_environment"]["allocation"]["allocation_id"]
        [allocation] = (await harness.allocations.get_many([allocation_id], namespace=harness.prefix)).values()
        assert allocation["process_scope"]["state"] == "closed"
        assert allocation["process_scope"]["closure"]["active_processes"] == 0
        cleanup = cleanup_original(harness, "task_cleanup_" + allocation["lease_record"]["lease_token"])
        assert cleanup["status"] == "completed" and requests.count("/") == 1
        (tmp_path / "fixed-matrix-coverage.json").write_text(json.dumps({
            "subset": subset, "observed": observed, "origin": origin.model_dump(mode="json"),
            "native": native.model_dump(mode="json"), "bridge": bridge, "task": task,
            "allocation_scope": allocation["process_scope"], "cleanup_original": cleanup,
        }, indent=2), encoding="utf-8")


@asynccontextmanager
async def original_pg_jobs(h, jobs):
    settings = h.settings.model_copy(deep=True)
    suffix = uuid4().hex[:12]
    tables = [f"browser_native_artifact_{suffix}", f"browser_native_job_{suffix}"]
    settings.database.postgres_tool_artifact_table, settings.database.postgres_tool_job_table = tables
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        for table in tables:
            cur.execute("SELECT to_regclass(%s) AS present", (table,))
            assert cur.fetchone()["present"] is None
    store, previous = PostgresToolJobStore(settings), jobs._store
    try:
        await store.initialize()
        for job in await jobs.list_jobs():
            await store.save_job(job)
        jobs._store = store
        yield settings
    finally:
        jobs._store = previous
        _drop_tables(settings, tables)


async def test_original_pg_browser_jobs_and_artifacts_survive_reader_recreation(harness, tmp_path, page_target):
    url, requests, _ = page_target
    async with browser_source(harness, tmp_path, url) as (values, http):
        runtime, queue, jobs, origin, _tc, context, arguments = values
        async with original_pg_jobs(harness, jobs) as settings:
            _task, bridge = await execute_browser(http)
            fresh = ToolJobService(PostgresToolJobStore(settings))
            [record] = bridge["mode_call_results"]
            job = await fresh.get_job(record["job_id"])
            assert job.artifact_count == len(await fresh.list_artifacts(tool_job_id=job.id)) > 0
            assert await fresh.get_job(origin.id) == await jobs.get_job(origin.id)
            runtime._tool_job_service = fresh
            runtime._runner_service = CompatibilityRunnerService(settings=settings_for(tmp_path))
            before = queue._state_path.read_bytes(), await fresh.get_job_detail(origin.id), await fresh.get_job_detail(job.id)
            observed = await runtime.handle(arguments, context)
            [row] = observed["browser_observations"]
            assert row["status"] == "passed" and row["passed_count"] == row["assertion_count"] == 3
            assert row["environment_status"] == "matched" and row["environment_verified"] is True
            assert row["tool_job_id"] == job.id
            assert await runtime.handle(arguments, context) == observed and requests.count("/") == 1
            assert (queue._state_path.read_bytes(), await fresh.get_job_detail(origin.id), await fresh.get_job_detail(job.id)) == before
            allocation_id = row["browser_environment"]["allocation"]["allocation_id"]
            [allocation] = (await harness.allocations.get_many([allocation_id], namespace=harness.prefix)).values()
            assert allocation["process_scope"]["state"] == "closed"
            assert allocation["process_scope"]["closure"]["active_processes"] == 0
            cleanup = cleanup_original(harness, "task_cleanup_" + allocation["lease_record"]["lease_token"])
            assert cleanup["status"] == "completed"
            from src.application.compatibility.case_verification import verify_compatibility_case_job
            from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService
            from src.runtime.postgres_requirement_execution_store import PostgresRequirementExecutionStore
            from src.schemas.case_execution import AgentCaseExecutionContext
            from src.schemas.tool_runtime import ModelToolCall, ToolExecutionRecord
            from src.schemas.run_management import TestCaseResultRecord
            from datetime import datetime, timezone
            from copy import deepcopy
            from types import SimpleNamespace
            tools = ToolRuntimeService(settings=settings, tool_job_service=fresh,
                compatibility_runner_service=runtime._runner_service)
            query_context = deepcopy(context)
            query_context.tool_job_id = ""
            query_record = await tools.execute(ToolRegistry().get("compatibility-test-runner"),
                ModelToolCall(id="pg-matrix-query", name="compatibility-test-runner", arguments=arguments),
                query_context)
            query_job = await fresh.get_job(query_record.job_id)
            assert query_job.output_payload == {**observed, "artifacts": [], "metrics": {}, "trace_id": context.trace_id}
            fixed = AgentCaseExecutionContext.model_validate(context.context_bundle["case_execution"])
            check = verify_compatibility_case_job(fixed, fixed.steps[0],
                CompatibilityPlan.model_validate(fixed.steps[0].content_json["compatibility_plan"]),
                query_job, origin_job=await fresh.get_job(origin.id))
            assert check["status"] == "passed" and check["actual"]["assertion_count"] == 3
            origin_record = ToolExecutionRecord(call_id=origin.call_id, job_id=origin.id,
                tool_key=origin.tool_key, tool_name=origin.tool_name, status=origin.status.value,
                trace_id=origin.trace_id, summary=origin.summary)
            outcome = await AgentCaseAssessmentService(fresh).assess(context=fixed,
                receipt={"schema_version": 1, "steps": [{"item_key": "target", "status": "passed",
                    "summary": "Original PG browser matrix", "checks": []}]},
                tool_records=[origin_record, query_record], session_id=context.session_id, turn_id=context.turn_id,
                attempt_id="attempt", model_key="fixture", lease_token="lease")
            assert outcome.completion.status == "passed"
            result = TestCaseResultRecord(id="result", run_id=fixed.run_id, run_item_id=fixed.run_item_id,
                attempt_id="attempt", attempt_no=1, case_id="case", case_version_id="version",
                created_at=datetime.now(timezone.utc), payload_hash="a" * 64,
                **outcome.completion.model_dump(exclude={"lease_token"}))
            requirement_reader = object.__new__(PostgresRequirementExecutionStore)
            requirement_reader._jobs = settings.database.postgres_tool_job_table
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                sources = requirement_reader._tools(cur, fixed.project_id, result,
                    outcome.verification_results[0].id, check,
                    fixed=SimpleNamespace(business_content=lambda: fixed.steps[0].content_json))
            assert [source["job_id"] for source in sources] == [origin.id, query_job.id]
            (tmp_path / "pg-browser-observations.json").write_text(json.dumps({
                "job": job.model_dump(mode="json"), "observed": observed, "bridge": bridge,
                "artifact_count": job.artifact_count, "requests": requests,
                "allocation_scope": allocation["process_scope"], "cleanup_original": cleanup,
                "query_job": query_job.model_dump(mode="json"), "check": check,
                "assessment": outcome.completion.model_dump(mode="json"), "requirement_tool_sources": sources,
            }, indent=2), encoding="utf-8")
