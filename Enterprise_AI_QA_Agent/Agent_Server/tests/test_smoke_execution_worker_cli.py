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


@pytest.mark.asyncio
async def test_smoke_case_runs_through_production_api_outbox_and_worker(tmp_path):
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = b'{"status":"ok"}'
            self.send_response(200)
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
        _objects,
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
                assert detail["results"][0]["status"] == "passed", detail
                assert detail["results"][0]["verification_ids"]
                assert requests == ["/health"]
        finally:
            await worker_queue.close()
            target.shutdown()
            target.server_close()
            target_thread.join(timeout=5)
            assert not target_thread.is_alive()
