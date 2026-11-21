"""A real Runner CLI consumes the same formal graph's frozen browser matrix.

The graph/Worker is in the parent harness. The shipped Runner CLI is a cold
independent process, with actual loopback routes, SQLite and native mode calls.
"""
import asyncio
from copy import deepcopy
import json
import logging
import os
import socket
import sqlite3
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI

from src.api.routes.compatibility import router
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
from src.schemas.browser_task import BrowserTaskDefinition
from src.schemas.compatibility_runner import CompatibilityModeExecutionQuery
from tests import test_compatibility_query_controlled_case as formal_query
from tests.test_compatibility_browser_execution import browser_plan
from tests.test_compatibility_browser_matrix import extend_matrix
from tests.test_compatibility_query_controlled_case import (
    pytestmark as original_marks, harness, reviewed_domain, formal_harness,
    TRANSPORTS, compatibility_case, run_native_query,
)
from tests.test_live_browser_leases import harness as browser_harness
from tests.test_native_browser_task import page_target, native_task


pytestmark = [*original_marks, pytest.mark.skipif(os.getenv("RUN_LIVE_BROWSER_TESTS") != "1",
    reason="requires owned loopback, fixed Chromium/Firefox, PG/Redis and scoped RustFS")]


def read_journal(path):
    with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as database:
        database.row_factory = sqlite3.Row
        entries = [{**dict(row), "task": json.loads(row["task"]),
            "payload": json.loads(row["payload"]) if row["payload"] else None}
            for row in database.execute("SELECT assignment,task,phase,payload,reason FROM entries ORDER BY assignment")]
        identity, = database.execute("SELECT value FROM identity").fetchone()
        pending = [dict(row) for row in database.execute("SELECT * FROM pending_poll")]
    return {"identity": json.loads(identity), "entries": entries, "pending_poll": pending}


async def deliver_via_original_cli(h, queue, tasks, *, evidence_root, observed,
        execute_api=False, execute_browser=False, forged_checks=False, before_browser_task=None):
    assert execute_browser and not execute_api and not forged_checks
    app = FastAPI()
    app.state.compatibility_runner_service = queue
    app.state.tool_registry = h.tool_registry
    app.state.tool_runtime_service = h.tools
    app.include_router(router, prefix="/api/v1")
    journal_path = evidence_root / "runner-state.sqlite3"
    by_id = {task.task_id: task for task in tasks}
    observed.update(http=[], reports=[], processes=[], bridges={})
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    origin = f"http://127.0.0.1:{listener.getsockname()[1]}"
    runner_id = "controlled-runner"
    prefix = f"/api/v1/compatibility/runners/{runner_id}/tasks/"

    @app.middleware("http")
    async def capture_original_boundaries(request, call_next):
        path = request.url.path
        if request.method == "POST" and path.startswith(prefix):
            task_id = path[len(prefix):].split("/", 1)[0]
            if path.endswith("/mode-calls/execute") and before_browser_task is not None:
                before_browser_task(by_id[task_id].environment_id)
            if path.endswith("/report"):
                local = read_journal(journal_path)
                entry, = [entry for entry in local["entries"] if entry["task"]["task_id"] == task_id]
                assert entry["phase"] == "report_ready"
                assert entry["payload"] == json.loads(await request.body())
                query_path = prefix + task_id + "/mode-calls/execution"
                before = queue._state_path.read_bytes()
                async with httpx.AsyncClient(base_url=origin) as client:
                    response = await client.get(query_path, params={"assignment_id": entry["assignment"]})
                assert response.status_code == 200, response.text
                query = CompatibilityModeExecutionQuery.model_validate(response.json())
                assert query.status == "available" and query.execution_authority is False
                assert queue._state_path.read_bytes() == before
                assert query.evidence.response["mode_call_results"] == entry["payload"]["result"]["mode_call_results"]
                observed["bridges"][task_id] = query.evidence.response
                observed["reports"].append({"task_id": task_id, "entry": entry, "query": response.json()})
        response = await call_next(request)
        observed["http"].append({"method": request.method, "path": path, "status": response.status_code})
        return response

    selectors = [task.runner_selector for task in tasks]
    capabilities = sorted({capability for selector in selectors for capability in selector["capabilities"]})
    versions = {selector["browser"]: selector["browser_version"] for selector in selectors
        if selector.get("browser") and selector.get("browser_version")}
    arguments = [sys.executable, "-X", "utf8", "-m", "src.application.compatibility.runner_client",
        "--base-url", origin, "--runner-id", runner_id, "--capabilities", ",".join(capabilities),
        "--metadata-json", json.dumps({"browser_versions": versions}), "--max-parallel", str(len(tasks)),
        "--executor", "server-mode-calls", "--state-file", str(journal_path), "--once"]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=5))
    serving = asyncio.create_task(server.serve(sockets=[listener]))

    def run_cli(index):
        with (evidence_root / f"runner-{index}.stdout").open("xb") as stdout, \
                (evidence_root / f"runner-{index}.stderr").open("xb") as stderr:
            process = subprocess.Popen(arguments, cwd=Path(__file__).resolve().parents[1],
                stdout=stdout, stderr=stderr,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
            try:
                result = process.wait(timeout=180)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=15)
                raise
        output = (evidence_root / f"runner-{index}.stdout").read_text(encoding="utf-8")
        error = (evidence_root / f"runner-{index}.stderr").read_text(encoding="utf-8")
        observed["processes"].append({"pid": process.pid, "parent_pid": os.getpid(), "returncode": result,
            "stdout": output, "stderr": error})
        assert result == 0, {"stdout": output, "stderr": error}
        return output

    try:
        async with asyncio.timeout(10):
            while not server.started:
                if serving.done():
                    await serving
                    pytest.fail("Owned loopback server exited before readiness")
                await asyncio.sleep(.05)
        first = await asyncio.to_thread(run_cli, 1)
        assert first.count("reported task=") == len(tasks)
        observed["acknowledged_journal"] = read_journal(journal_path)
        assert observed["acknowledged_journal"] == {
            "identity": [1, origin, runner_id], "entries": [], "pending_poll": []}
        originals = deepcopy(queue._tasks), await h.jobs.list_jobs(session_id=tasks[0].metadata["case_action_origin"]["case_action_binding"]["session_id"])
        again = await asyncio.to_thread(run_cli, 2)
        assert "no tasks" in again and "reported task=" not in again
        assert (queue._tasks, await h.jobs.list_jobs(
            session_id=tasks[0].metadata["case_action_origin"]["case_action_binding"]["session_id"])) == originals
        assert read_journal(journal_path) == observed["acknowledged_journal"]
        observed["arguments"] = arguments
        return observed["bridges"]
    finally:
        server.should_exit = True
        await asyncio.wait_for(serving, timeout=10)
        listener.close()
        (evidence_root / "independent-runner.json").write_text(json.dumps(observed, indent=2), encoding="utf-8")


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("broken", [False, True])
async def test_formal_matrix_uses_original_runner_cli_and_durable_journal(
        formal_harness, browser_harness, tmp_path, page_target, transport, broken, monkeypatch):
    url, requests, fault = page_target
    plan = browser_plan(url + "reviewed")
    plan.environments = plan.environments[:1]
    plan.cases = plan.cases[:1]
    task = native_task(url + "reviewed")
    task["task_id"] = "launch"
    plan.cases[0].browser_task = BrowserTaskDefinition.model_validate(task)
    plan.cases[0].assertions = [row["description"] for row in task["assertions"]]
    extend_matrix(plan)
    cells = {(env.environment_id, case.case_id): not (broken and env.environment_id == "firefox")
        for env in plan.environments for case in plan.cases}

    def before_task(environment_id):
        fault[0] = broken and environment_id == "firefox"

    observed = {}
    async def delivery(*args, **kwargs):
        return await deliver_via_original_cli(*args, **kwargs, evidence_root=tmp_path, observed=observed)
    monkeypatch.setattr(formal_query, "deliver_original_tasks", delivery)
    handler = logging.FileHandler(tmp_path / "activity-originals.log", encoding="utf-8")
    handler.addFilter(ContextFilter())
    handler.setFormatter(ContextFormatter(LOG_FORMAT))
    loggers = [logging.getLogger("src.runtime." + name)
        for name in ("framework_worker_activity", "postgres_tool_job_store", "resource_lease_manager")]
    for logger in loggers:
        logger.addHandler(handler)
    try:
        await run_native_query(formal_harness, tmp_path, transport, "reported", plan=plan,
            formal_context=compatibility_case(formal_harness, plan, selected_subset=False),
            browser_harness=browser_harness, browser_cells=cells, before_browser_task=before_task,
            target_requests=requests, model_budget_version=3)
    finally:
        for logger in loggers:
            logger.removeHandler(handler)
        handler.close()
    outcome = json.loads((tmp_path / "compatibility-query-outcome.json").read_text(encoding="utf-8"))
    assert requests == ["/reviewed"] * 4
    assert (tmp_path / "runner-state.sqlite3").is_file(), "The formal matrix did not traverse a durable Runner CLI"
    assert len(outcome["native_browser_jobs"]) == 4 and len(outcome["runner_tasks"]) == 2
    matrix = outcome["query_job"]["output_payload"]["matrix_adjudication"]
    result, = outcome["run"]["results"]
    assert matrix["status"] == result["status"] == ("failed" if broken else "passed")
    assert matrix["assertion_count"] == 12 and matrix["passed_count"] == (10 if broken else 12)
    assert matrix == outcome["public_verifications"][1]["metadata"]["matrix_adjudication"]
    assert matrix == result["actual"]["verification_results"][0]["metadata"]["checks"][0]["actual"]
    assert len(observed["reports"]) == len(observed["bridges"]) == 2
    assert len({row["pid"] for row in observed["processes"]}) == 2
    assert all(row["pid"] != os.getpid() and row["returncode"] == 0 for row in observed["processes"])
    assert len([row for row in observed["http"] if row["method"] == "POST"
        and row["path"].endswith("/mode-calls/execute")]) == 2
    assert len([row for row in observed["http"] if row["method"] == "POST"
        and row["path"].endswith("/report")]) == 2
    assert all(row["status"] == 200 for row in observed["http"])
    uris = [artifact["uri"] for evidence in outcome["browser_evidence_by_job"].values()
        for artifact in evidence["artifacts"]]
    assert len(uris) == len(set(uris)) == 24
