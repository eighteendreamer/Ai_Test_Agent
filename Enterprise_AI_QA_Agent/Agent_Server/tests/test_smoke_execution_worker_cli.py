from __future__ import annotations

import asyncio
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import os
from threading import Thread
from uuid import uuid4

import httpx
import pytest
from pydantic import SecretStr

from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from tests.test_execution_worker_cli import (
    child_environment,
    free_port,
    isolated_runtime,
    wait_api,
)


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires isolated PostgreSQL/Redis and owned API/Worker processes",
)


def _rustfs_uris(value):
    if isinstance(value, dict):
        for child in value.values():
            yield from _rustfs_uris(child)
    elif isinstance(value, list):
        for child in value:
            yield from _rustfs_uris(child)
    elif isinstance(value, str) and value.startswith("rustfs://"):
        yield value


@pytest.mark.asyncio
@pytest.mark.parametrize("regression", [False, True], ids=["pass", "failure-regression"])
async def test_smoke_case_runs_through_production_api_outbox_and_worker(tmp_path, regression):
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = b'{"status":"ok"}'
            self.send_response(500 if regression and len(requests) == 1 else 200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    target = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    target_thread = Thread(target=target.serve_forever, daemon=True)
    target_thread.start()
    target_url = f"http://127.0.0.1:{target.server_port}/health"

    redis_url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL", "").strip()
    assert redis_url, "isolated Redis must be supplied by the test environment"

    async with isolated_runtime(tmp_path, redis_url=redis_url) as (
        settings,
        processes,
        _run_queue,
        objects,
        _owned_objects,
    ):
        settings.api_auth_token = SecretStr(uuid4().hex)
        settings.orchestration.redis_task_dispatch_enabled = True
        settings.deep_agents.enabled = False
        settings.deep_agents.controlled_case_execution_enabled = False
        processes.env = child_environment(settings)
        api_port = free_port()
        api = processes.start(
            "smoke-production-api",
            "-m",
            "uvicorn",
            "src.main:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(api_port),
        )
        worker_queue = RedisTaskQueue(
            settings.database.redis_url,
            stream=settings.orchestration.redis_task_stream,
            group=settings.orchestration.redis_task_consumer_group,
            socket_timeout_seconds=1,
        )
        await worker_queue.connect()
        try:
            async with httpx.AsyncClient(
                base_url=f"http://127.0.0.1:{api_port}/api/v1",
                timeout=60,
                headers={"Authorization": "Bearer " + settings.api_auth_token.get_secret_value()},
            ) as client:
                await wait_api(client, api)

                async def post(path, payload, status):
                    response = await client.post(path, json=payload)
                    assert response.status_code == status, (path, response.status_code, response.text)
                    return response.json()

                async def get(path):
                    response = await client.get(path)
                    assert response.status_code == 200, (path, response.status_code, response.text)
                    return response.json()

                project = await post(
                    "/projects",
                    {
                        "project_key": "smoke-cli-" + uuid4().hex[:10],
                        "name": "Smoke CLI",
                        "base_url": target_url,
                    },
                    201,
                )
                session = await post(
                    "/sessions",
                    {
                        "title": "Smoke worker session",
                        "project_id": project["id"],
                        "mode_key": "smoke_testing",
                        "session_mode": "background_task",
                        "runtime_mode": "background",
                    },
                    200,
                )
                case = await post(
                    f"/projects/{project['id']}/test-cases",
                    {
                        "case_key": "smoke-health",
                        "title": "Loopback health",
                        "mode_key": "smoke_testing",
                        "case_type": "health",
                        "steps": [
                            {
                                "order": 1,
                                "action": "GET health",
                                "data": {"endpoint": target_url, "method": "GET"},
                            }
                        ],
                        "assertions": [{"kind": "status_code", "expected": 200}],
                        "test_data": {},
                        "source_refs": [{"source_type": "manual", "source_id": "smoke-cli"}],
                        "model_key": "manual",
                        "prompt_version": "manual-v1",
                        "skill_versions": {"manual": "v1"},
                    },
                    201,
                )
                case_id = case["case"]["id"]
                version_id = case["version"]["id"]
                await post(f"/test-cases/{case_id}/submit-review", {}, 200)
                await post(f"/test-cases/{case_id}/activate", {}, 200)
                suite = await post(
                    f"/projects/{project['id']}/suites",
                    {
                        "name": "Smoke CLI suite",
                        "items": [{"case_id": case_id, "case_version_id": version_id}],
                    },
                    201,
                )
                created = await post(
                    f"/suites/{suite['suite']['id']}/runs",
                    {"mode_key": "smoke_testing", "session_id": session["id"]},
                    201,
                )
                run_id = created["run"]["id"]

                assert await PostgresTaskOutbox(settings).relay_once(worker_queue, limit=1) == 1
                worker = processes.start(
                    "smoke-production-worker",
                    "-m",
                    "src.cli.run_redis_worker",
                    "--once",
                    "--worker-id",
                    "smoke-production-worker",
                )
                assert await processes.wait(worker, timeout=180) == 0

                detail = await get(f"/runs/{run_id}")
                assert detail["run"]["status"] == "completed", detail
                original_result = detail["results"][0]
                if not regression:
                    assert original_result["status"] == "passed", detail
                    assert original_result["verification_ids"]
                    uris = sorted(set(_rustfs_uris(original_result["actual"])))
                    assert any("/approved-plan." in uri for uri in uris), uris
                    assert any("/run-result.json" in uri for uri in uris), uris
                    assert any("evidence" in uri and "manifest" in uri for uri in uris), uris
                    for uri in uris:
                        stored = await objects.read_object_uri(uri)
                        assert stored["content"], uri
                    assert requests == ["/health"]
                    await processes.stop(api)
                    api = processes.start(
                        "smoke-production-api-restarted",
                        "-m",
                        "uvicorn",
                        "src.main:app",
                        "--host",
                        "127.0.0.1",
                        "--port",
                        str(api_port),
                    )
                    await wait_api(client, api)
                    restarted = await get(f"/runs/{run_id}")
                    assert restarted["run"]["status"] == "completed"
                    assert restarted["results"][0]["status"] == "passed"
                    restarted_uris = sorted(set(_rustfs_uris(restarted["results"][0]["actual"])))
                    assert set(restarted_uris) == set(uris)
                    for uri in restarted_uris:
                        stored = await objects.read_object_uri(uri)
                        assert stored["content"], uri
                    return

                assert original_result["status"] in {"failed", "error", "blocked"}, detail
                regression_run = await post(
                    f"/runs/{run_id}/regression",
                    {"result_ids": [original_result["id"]]},
                    201,
                )
                assert regression_run["run"]["run_kind"] == "regression"
                regression_run_id = regression_run["run"]["id"]
                assert await PostgresTaskOutbox(settings).relay_once(worker_queue, limit=1) == 1
                regression_worker = processes.start(
                    "smoke-regression-worker",
                    "-m",
                    "src.cli.run_redis_worker",
                    "--once",
                    "--worker-id",
                    "smoke-regression-worker",
                )
                assert await processes.wait(regression_worker, timeout=180) == 0
                retried = await get(f"/runs/{regression_run_id}")
                assert retried["run"]["status"] == "completed", retried
                assert retried["run"]["run_kind"] == "regression"
                assert retried["results"][0]["status"] == "passed", {
                    "result": {
                        key: retried["results"][0].get(key)
                        for key in ("status", "summary", "error_message", "actual", "verification_ids", "tool_job_id")
                    },
                    "requests": requests,
                }
                assert retried["results"][0]["regression_source_result_id"] == original_result["id"]
                assert requests == ["/health", "/health"]
        finally:
            await worker_queue.close()
            target.shutdown()
            target.server_close()
            target_thread.join(timeout=5)
            assert not target_thread.is_alive()
