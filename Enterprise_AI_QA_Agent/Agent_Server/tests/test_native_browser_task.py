"""Fixed browser tasks use real page effects and the original leased workflow."""
import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Thread
from uuid import uuid4

import pytest

from src.application.runtime.tool_job_service import ToolJobService
from src.application.runtime.tool_runtime_service import ToolExecutionContext, ToolRuntimeService
from src.registry.tools import ToolRegistry
from src.runtime.resource_lease_manager import ExpiredResourceLease
from src.runtime.tool_job_store import InMemoryToolJobStore
from src.schemas.browser_task import BrowserTaskDefinition
from src.schemas.tool_runtime import ModelToolCall
from src.schemas.tool_runtime import ToolExecutionRecord
from tests.test_live_browser_leases import harness, context, cleanup_original
from tests.test_compatibility_browser_execution import browser_plan
from tests.test_compatibility_dispatch_result import original
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from src.api.routes.compatibility import router


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS") != "1",
        reason="requires actual leased Chromium, PG/Redis and owned loopback page"),
]


@pytest.fixture
def page_target():
    requests, broken = [], [False]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass
        def do_GET(self):
            requests.append(self.path)
            body = ('<!doctype html><meta charset="utf-8"><title>Fixed browser</title>'
                '<link rel="icon" href="data:image/gif;base64,R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7">'
                '<input id="note"><button id="run" onclick="'
                + ("" if broken[0] else "document.querySelector('#count').textContent='1'")
                + '">Run</button><span id="count">0</span>').encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/", requests, broken
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()


def native_task(url, marker="  reviewed  "):
    return {"task_id": "fixed-browser", "target_url": url,
        "actions": [{"type": "fill", "selector": "#note", "value": marker},
            {"type": "click", "selector": "#run"}, {"type": "wait", "seconds": 0},
            {"type": "scroll", "y": 0}],
        "assertions": [
            {"description": "Counter is one", "javascript": "Number(document.querySelector('#count').textContent)", "expected": 1},
            {"description": "Input matches frozen value", "javascript": "document.querySelector('#note').value", "expected": marker},
            {"description": "Typed values preserved", "javascript": "({flag:false,zero:0,empty:null})",
                "expected": {"flag": False, "zero": 0, "empty": None}},
        ]}


def execution_context():
    original = context()
    return ToolExecutionContext(session_id=original["session_id"], turn_id=original["turn_id"],
        trace_id="fixed-browser", user_message="Run the frozen browser task", normalized_input="Run frozen task",
        context_bundle=original["context_bundle"])


@pytest.mark.parametrize("broken", [False, True])
async def test_native_fixed_task_observes_real_page_and_original_environment(harness, tmp_path, page_target, broken):
    h = harness
    url, requests, fault = page_target
    fault[0] = broken
    service = h.service()
    service._playwright_cli._artifact_root = service._artifact_root
    jobs = ToolJobService(InMemoryToolJobStore())
    tools = ToolRuntimeService(settings=h.settings, tool_job_service=jobs, mcp_runtime_service=service)
    task = native_task(url)
    call = ModelToolCall(id="fixed-native-task", name="browser-control", arguments={"action": "execute_task",
        "task": task, "launch": {"browser": "chromium", "viewport": {"width": 1111, "height": 777}}})
    record = await tools.execute(ToolRegistry().get("browser-control"), call, execution_context())
    assert record.status == "completed", record.output
    result = record.output["task_result"]
    assert result["status"] == ("failed" if broken else "passed")
    assert result["assertion_count"] == 3 and result["failed_count"] == (1 if broken else 0)
    assert result["passed_count"] == (2 if broken else 3)
    assert result["definition"] == BrowserTaskDefinition.model_validate(task).model_dump(mode="json")
    assert result["checks"][0]["actual"] == (0 if broken else 1)
    assert result["checks"][1]["actual"] == "  reviewed  "
    assert result["checks"][2]["actual"] == {"flag": False, "zero": 0, "empty": None}
    assert record.output["steps"][-2]["seconds"] == 0 and record.output["steps"][-1]["delta_y"] == "0"
    observed = result["browser_environment"]
    assert observed["browser_type"] == "chromium" and observed["viewport"] == {"width": 1111, "height": 777}
    assert observed["session_name"] == result["session_name"]
    assert result["page_url"] == url and requests.count("/") == 1
    allocation_id = observed["allocation"]["allocation_id"]
    [row] = (await h.allocations.get_many([allocation_id], namespace=h.prefix)).values()
    assert row["session_name"] == result["session_name"]
    assert row["lease_record"]["run_id"] == context()["context_bundle"]["test_run_id"]
    assert row["process_scope"]["state"] == "closed" and row["process_scope"]["closure"]["active_processes"] == 0
    lease = ExpiredResourceLease.from_payload(row["lease_record"])
    assert await h.receipts.completed("task_cleanup_" + lease.lease_token, allocation_id=allocation_id,
        lease=lease, namespace=h.prefix)
    assert not await h.manager.usage_snapshot() and service._playwright_cli._sessions == {}
    saved = await jobs.get_job(record.job_id)
    assert saved.output_payload["task_result"] == result
    assert await tools.record_from_job(saved) == record
    (tmp_path / "fixed-browser-evidence.json").write_text(json.dumps({
        "broken": broken, "request_paths": requests, "job": saved.model_dump(mode="json"),
        "result": result, "allocation_scope": row["process_scope"],
        "cleanup_original": cleanup_original(h, "task_cleanup_" + lease.lease_token),
    }, indent=2), encoding="utf-8")


async def test_fixed_task_without_native_job_identity_does_not_launch(harness, page_target):
    h = harness
    url, requests, _ = page_target
    service = h.service()
    result = await service.call("browser", "browser-control", {"action": "execute_task", "task": native_task(url)}, context())
    assert result["status"] == "failed" and result["error"] == "browser_task_job_identity_required"
    assert result["browser_started"] is False and requests == []
    assert service._playwright_cli._sessions == {} and not await h.manager.usage_snapshot()


async def test_parallel_native_tasks_have_distinct_original_job_scopes(harness, page_target):
    h = harness
    url, _, _ = page_target
    await h.manager.configure_quota(scope="resource_type", identifier="browser", limit=2)
    service = h.service()
    service._playwright_cli._artifact_root = service._artifact_root
    tools = ToolRuntimeService(settings=h.settings, tool_job_service=ToolJobService(InMemoryToolJobStore()),
        mcp_runtime_service=service)
    async def run(marker):
        return await tools.execute(ToolRegistry().get("browser-control"), ModelToolCall(
            id=uuid4().hex, name="browser-control",
            arguments={"action": "execute_task", "task": native_task(url, marker)}), execution_context())
    records = await asyncio.gather(run("first"), run("second"))
    assert all(row.status == "completed" and row.output["task_result"]["status"] == "passed" for row in records)
    results = [row.output["task_result"] for row in records]
    assert len({row["session_name"] for row in results}) == 2
    assert len({row["browser_environment"]["allocation"]["allocation_id"] for row in results}) == 2
    assert not await h.manager.usage_snapshot() and service._playwright_cli._sessions == {}


async def test_original_mode_bridge_inherits_formal_identity_for_native_page(harness, tmp_path, page_target):
    h = harness
    url, requests, _ = page_target
    plan = browser_plan(url)
    plan.environments = plan.environments[:1]
    plan.cases = plan.cases[:1]
    _runtime, queue, jobs, origin, *_ = await original(tmp_path, plan=plan)
    mcp = h.service()
    mcp._playwright_cli._artifact_root = mcp._artifact_root
    tools = ToolRuntimeService(settings=h.settings, tool_job_service=jobs, mcp_runtime_service=mcp,
        compatibility_runner_service=queue)
    app = FastAPI()
    app.state.compatibility_runner_service, app.state.tool_runtime_service = queue, tools
    app.state.tool_registry = ToolRegistry()
    app.include_router(router, prefix="/api/v1")
    prefix = "/api/v1/compatibility"
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http:
        registered = await http.post(f"{prefix}/runners/register", json={"runner_id": "native-browser",
            "capabilities": ["local_browser", "chromium"], "metadata": {"assignment_fencing_version": 1}})
        assert registered.status_code == 200, registered.text
        polled = await http.post(f"{prefix}/runners/native-browser/tasks/poll")
        assert polled.status_code == 200
        [task] = polled.json()["tasks"]
        endpoint = f'{prefix}/runners/native-browser/tasks/{task["task_id"]}/mode-calls'
        params = {"assignment_id": task["metadata"]["assignment_id"]}
        response = await http.post(f"{endpoint}/execute", params=params)
        assert response.status_code == 200, response.text
        [record] = response.json()["mode_call_results"]
        assert record["status"] == "completed", record
        job = await jobs.get_job(record["job_id"])
        assert job.metadata["compatibility_mode_scope"] == "original-case-root-v1"
        for key in ("project_id", "run_id", "run_item_id", "attempt_id"):
            assert job.metadata.get(key) == origin.metadata[key]
        assert job.session_id == origin.session_id and job.turn_id == task["dispatch_id"] != origin.turn_id
        assert "case_action_binding" not in job.metadata
        result = job.output_payload["task_result"]
        assert result["status"] == "passed" and requests.count("/") == 1
        allocation_id = result["browser_environment"]["allocation"]["allocation_id"]
        [allocation] = (await h.allocations.get_many([allocation_id], namespace=h.prefix)).values()
        for key in ("project_id", "run_id", "run_item_id", "attempt_id"):
            assert allocation["lease_record"][key] == origin.metadata[key]
        assert allocation["lease_record"]["turn_id"] == job.turn_id
        assert allocation["process_scope"]["state"] == "closed"
        assert allocation["process_scope"]["closure"]["active_processes"] == 0
        assert await tools.record_from_job(job) == ToolExecutionRecord.model_validate(record)
        before = queue._state_path.read_bytes(), await jobs.get_job_detail(job.id)
        queried = await http.get(f"{endpoint}/execution", params=params)
        assert queried.status_code == 200 and queried.json()["status"] == "available"
        assert queried.json()["evidence"]["response"] == response.json()
        assert (await http.post(f"{endpoint}/execute", params=params)).status_code == 409
        assert (queue._state_path.read_bytes(), await jobs.get_job_detail(job.id)) == before
        assert requests.count("/") == 1
        (tmp_path / "bridge-browser-evidence.json").write_text(json.dumps({
            "origin": origin.model_dump(mode="json"), "job": job.model_dump(mode="json"),
            "bridge": queried.json()["evidence"], "allocation": {
                "lease_record": allocation["lease_record"], "process_scope": allocation["process_scope"]},
            "cleanup_original": cleanup_original(h, "task_cleanup_" + allocation["lease_record"]["lease_token"]),
        }, indent=2), encoding="utf-8")
