"""Owned HTTP response gate; all operations still reach production endpoints."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
import hashlib
import json
import socket

from fastapi import FastAPI, Request, Response
import httpx
import pytest
import uvicorn

from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_compatibility_runner_controlled_case import read_journal


SUFFIXES = {"mode_result": "/mode-calls/execute", "artifact_upload": "/artifacts/upload", "report": "/report"}


@asynccontextmanager
async def response_gate(origin, boundary, output, *, expected_server_loss=False):
    assert boundary in SUFFIXES
    app = FastAPI()
    entered, release = asyncio.Event(), asyncio.Event()
    rows, errors = [], []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    address = f"http://127.0.0.1:{listener.getsockname()[1]}"
    async with httpx.AsyncClient(base_url=origin, timeout=120) as upstream:
        @app.api_route("/{path:path}", methods=["GET", "POST"])
        async def forward(request: Request, path: str):
            body = await request.body()
            target = "/" + path + ("?" + request.url.query if request.url.query else "")
            try:
                response = await upstream.request(request.method, target, content=body,
                    headers={key: value for key, value in request.headers.items()
                        if key.lower() not in {"host", "content-length", "connection"}})
                row = {"method": request.method, "path": "/" + path, "query": request.url.query,
                    "status": response.status_code, "request_body": json.loads(body) if body else None,
                    "response_body": response.json(), "response_sha256": hashlib.sha256(response.content).hexdigest()}
                rows.append(row)
                if request.method == "POST" and row["path"].endswith(SUFFIXES[boundary]) and not entered.is_set():
                    assert response.status_code == 200, row
                    entered.set()
                    await release.wait()
                return Response(content=response.content, status_code=response.status_code,
                    headers={key: value for key, value in response.headers.items()
                        if key.lower() not in {"content-length", "transfer-encoding", "content-encoding", "connection"}})
            except BaseException as exc:
                errors.append(type(exc).__name__)
                if expected_server_loss and isinstance(exc, httpx.TransportError):
                    # The owned upstream is intentionally hard-killed. Retain
                    # the actual failed hop and expose it as a 502 to the
                    # downstream; never substitute a successful mode result.
                    content = json.dumps({"detail": "injected_server_transport_loss",
                        "error_type": type(exc).__name__}).encode()
                    rows.append({"method": request.method, "path": "/" + path, "query": request.url.query,
                        "status": 502, "request_body": json.loads(body) if body else None,
                        "response_body": json.loads(content), "response_sha256": hashlib.sha256(content).hexdigest()})
                    return Response(content=content, status_code=502, media_type="application/json")
                raise

        server = uvicorn.Server(uvicorn.Config(app, log_level="warning", timeout_graceful_shutdown=5))
        serving = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    if serving.done():
                        await serving
                        pytest.fail("Owned response gate exited before readiness")
                    await asyncio.sleep(.05)
            yield address, entered, release, rows
        finally:
            release.set()
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=10)
            listener.close()
            with output.open("x", encoding="utf-8") as stream:
                json.dump({"boundary": boundary, "requests": rows, "errors": errors}, stream, indent=2)


def native_api_originals(settings, *, expected_status="completed"):
    with postgres_connect(settings) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute(f"SELECT to_jsonb(t) AS row FROM {settings.database.postgres_tool_job_table} t "
            "WHERE tool_key='api-test-runner' ORDER BY id")
        jobs = [row["row"] for row in cursor.fetchall()]
        cursor.execute(f"SELECT to_jsonb(a) AS row FROM {settings.database.postgres_tool_artifact_table} a "
            f"JOIN {settings.database.postgres_tool_job_table} j ON j.id=a.tool_job_id "
            "WHERE j.tool_key='api-test-runner' ORDER BY a.id")
        artifacts = [row["row"] for row in cursor.fetchall()]
    assert len(jobs) == 1 and jobs[0]["status"] == expected_status
    return {"jobs": jobs, "artifacts": artifacts}


async def kill_and_recover_runner(*, processes, settings, origin, boundary, journal, catalog,
        tmp_path, target_requests, pids, restart_server=None):
    evidence = {}
    async with response_gate(origin, boundary, tmp_path / "runner-fault-http.json") as (
            base_url, entered, release, rows):
        def start(name):
            return processes.start(name, "-m", "src.application.compatibility.runner_client",
                "--base-url", base_url, "--runner-id", "compatibility-cli",
                "--capabilities", "local_browser,chrome", "--max-parallel", "1",
                "--executor", "server-mode-calls", "--state-file", str(journal), "--once")
        killed = start("compat-runner-killed")
        pids.append(killed.pid)
        waiting_gate = asyncio.create_task(entered.wait())
        waiting_exit = asyncio.create_task(asyncio.to_thread(killed.wait, timeout=180))
        try:
            done, _ = await asyncio.wait({waiting_gate, waiting_exit}, timeout=180,
                return_when=asyncio.FIRST_COMPLETED)
            assert waiting_gate in done and entered.is_set(), (
                "Runner exited or timed out before the original server committed the selected response",
                killed.poll())
            assert killed.poll() is None
            local = read_journal(journal)
            entry, = local["entries"]
            assert entry["phase"] == {"mode_result": "executing",
                "artifact_upload": "uploading_idempotent", "report": "report_ready"}[boundary]
            if boundary == "mode_result":
                assert entry["reason"] == "mode_calls_execution_v1"
            assert target_requests == ["/reviewed"]
            original = native_api_originals(settings)
            state = json.loads(catalog.read_text())
            task, = state["tasks"]
            assert task["status"] == ("completed" if boundary == "report" else "assigned")
            identity = {key: deepcopy(value) for key, value in task["metadata"].items()
                if key.startswith("mode_calls_execution_") or key == "assignment_id"}
            assert identity["mode_calls_execution_status"] == "completed"
            gate_row, = [row for row in rows if row["method"] == "POST"
                and row["path"].endswith(SUFFIXES[boundary])]
            evidence.update(boundary=boundary, killed_pid=killed.pid, killed_journal=local,
                original_native=original, original_task=task, gate_response=gate_row)
            (tmp_path / "runner-before-hard-kill.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
            killed.kill()
            returncode = await asyncio.wait_for(waiting_exit, timeout=15)
            assert returncode != 0 and killed.poll() is not None
            if restart_server is not None:
                before_restart = catalog.read_bytes()
                evidence["server_restart"] = await restart_server()
                assert catalog.read_bytes() == before_restart
            release.set()
            assert native_api_originals(settings) == original
            recovered = start("compat-runner-recovered")
            pids.append(recovered.pid)
            assert await processes.wait(recovered, timeout=180) == 0
            assert native_api_originals(settings) == original and target_requests == ["/reviewed"]
            final_task, = json.loads(catalog.read_text())["tasks"]
            assert final_task["status"] == "completed"
            assert {key: value for key, value in final_task["metadata"].items()
                if key in identity} == identity
            assert read_journal(journal) == {
                "identity": [1, base_url, "compatibility-cli"], "entries": [], "pending_poll": []}
            assert sum(row["method"] == "POST" and row["path"].endswith("/mode-calls/execute") for row in rows) == 1
            assert sum(row["method"] == "GET" and row["path"].endswith("/mode-calls/execution") for row in rows) == (
                1 if boundary == "mode_result" else 0)
            uploads = [row for row in rows if row["method"] == "POST" and row["path"].endswith("/artifacts/upload")]
            assert len(uploads) == (2 if boundary == "artifact_upload" else 1)
            assert all(row["response_body"] == uploads[0]["response_body"] for row in uploads)
            reports = [row for row in rows if row["method"] == "POST" and row["path"].endswith("/report")]
            assert len(reports) == (2 if boundary == "report" else 1)
            assert all(row["request_body"] == reports[0]["request_body"]
                and row["response_body"] == reports[0]["response_body"] for row in reports)
            assert all(row["status"] == 200 for row in rows)
            artifact, = final_task["artifacts"]
            assert uploads[0]["response_body"] == artifact
            evidence.update(killed_returncode=returncode, recovered_pid=recovered.pid,
                recovered_journal=read_journal(journal), final_task=final_task,
                original_native_unchanged=True, recovery_additional_target_requests=0,
                request_counts={"execute": 1, "query": 1 if boundary == "mode_result" else 0,
                    "upload": len(uploads), "report": len(reports)})
            return evidence
        finally:
            release.set()
            waiting_gate.cancel()
            await asyncio.gather(waiting_gate, return_exceptions=True)
            if killed.poll() is None:
                killed.kill()
            await asyncio.gather(waiting_exit, return_exceptions=True)
            with (tmp_path / "runner-hard-kill-recovery.json").open("x", encoding="utf-8") as output:
                json.dump(evidence, output, indent=2)
