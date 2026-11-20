from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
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
from tests.test_rustfs_scoped_runtime import scoped_storage


pytestmark = pytest.mark.skipif(
    any(os.getenv(name) != "1" for name in ("RUN_LIVE_EXECUTION_CLI_TESTS", "RUN_LIVE_RUSTFS_TESTS")),
    reason="requires isolated PostgreSQL/Redis, owned API/Worker processes and restricted RustFS",
)

@asynccontextmanager
async def _smoke_runtime(tmp_path, redis_url, *, object_patterns=()):
    async with scoped_storage(
        tmp_path, runtime_uploads=True, object_patterns=("smoke-plans/*", *object_patterns),
    ) as (scoped_objects, _admin, _bucket):
        async with isolated_runtime(tmp_path, redis_url=redis_url) as resources:
            settings = resources[0]
            settings.storage = scoped_objects._settings.storage.model_copy(
                update={"artifact_root_dir": settings.storage.artifact_root_dir},
            )
            yield resources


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

    async with _smoke_runtime(tmp_path, redis_url) as (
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

                async def asset_bytes(result):
                    actual = result["actual"]
                    run_result = actual["run_result"]
                    uris = set(_rustfs_uris(actual))
                    assert actual["approved_plan_uri"] in uris
                    assert all(
                        key in run_result["rustfs_uris"]
                        for key in ("run_result_uri", "report_uri", "evidence_manifest_uri", "regression_candidates_uri")
                    )
                    retained = {}
                    for uri in sorted(uris):
                        assert uri.startswith("rustfs://" + settings.storage.rustfs_bucket + "/")
                        raw = (await objects.read_object_uri(uri))["content"]
                        assert raw, uri
                        retained[uri] = raw
                    result_json = json.loads(retained[actual["run_result_uri"]])
                    assert result_json["run_id"] == run_result["run_id"]
                    assert result_json["case_results"] == run_result["case_results"]
                    manifest = json.loads(retained[run_result["rustfs_uris"]["evidence_manifest_uri"]])
                    assert manifest == {
                        "plan_id": run_result["plan_id"], "run_id": run_result["run_id"],
                        "case_results": run_result["case_results"],
                    }
                    assert retained[actual["report_uri"]] == actual["report_markdown"].encode("utf-8")
                    return retained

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
                original_assets = await asset_bytes(original_result)
                (tmp_path / "original-smoke-asset-hashes.json").write_text(json.dumps({
                    uri: {"size_bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
                    for uri, raw in original_assets.items()
                }, indent=2), encoding="utf-8")
                if not regression:
                    assert original_result["status"] == "passed", detail
                    assert original_result["verification_ids"]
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
                    assert restarted["results"][0] == original_result
                    assert await asset_bytes(restarted["results"][0]) == original_assets
                    assert requests == ["/health"]
                    return

                assert original_result["status"] == "error", detail
                assert original_result["actual"]["run_result"]["status"] == "failed"
                assert original_result["actual"]["run_result"]["case_results"][0]["evidence"][0]["status_code"] == 500
                regression_run = await post(
                    f"/runs/{run_id}/regression",
                    {"result_ids": [original_result["id"]]},
                    201,
                )
                assert regression_run["run"]["run_kind"] == "regression"
                regression_run_id = regression_run["run"]["id"]
                assert regression_run_id != run_id
                assert regression_run["run"]["parent_run_id"] == run_id
                assert regression_run["items"][0]["case_version_id"] == version_id
                assert regression_run["items"][0]["id"] != created["items"][0]["id"]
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
                assert retried["results"][0]["id"] != original_result["id"]
                regression_assets = await asset_bytes(retried["results"][0])
                assert set(regression_assets).isdisjoint(original_assets)
                retained_parent = await get(f"/runs/{run_id}")
                assert retained_parent["results"][0] == original_result
                assert await asset_bytes(retained_parent["results"][0]) == original_assets
                assert requests == ["/health", "/health"]
        finally:
            await worker_queue.close()
            target.shutdown()
            target.server_close()
            target_thread.join(timeout=5)
            assert not target_thread.is_alive()
