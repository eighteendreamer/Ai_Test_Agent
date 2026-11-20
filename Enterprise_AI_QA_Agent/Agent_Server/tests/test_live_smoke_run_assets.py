"""Saved smoke runs retain their original objects when a reviewed plan reruns."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hashlib
import json
import os
from threading import Thread

import pytest

from src.application.projects.project_service import ProjectService
from src.application.projects.project_store import PostgresProjectStore
from src.application.runtime.tool_runtime_service import ToolExecutionContext
from src.infrastructure.postgres_runtime import postgres_connect
from src.modes.smoke_testing_mode.contracts import (
    SmokeApiStep, SmokeAssertion, SmokeCase, SmokeExecutionPlan, SmokeStep,
)
from src.modes.smoke_testing_mode.runtime import SmokeTestingModeRuntime
from src.schemas.project import ProjectCreateRequest
from tests.test_execution_worker_cli import isolated_runtime
from tests.test_rustfs_scoped_runtime import scoped_storage


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(
        any(os.getenv(name) != "1" for name in (
            "RUN_LIVE_EXECUTION_CLI_TESTS", "RUN_LIVE_RUSTFS_TESTS",
        )),
        reason="requires owned PG/MySQL/Redis resources, restricted RustFS and loopback HTTP",
    ),
]
RUN_ASSETS = ("run_result_uri", "report_uri", "evidence_manifest_uri", "regression_candidates_uri")


async def test_reviewed_smoke_plan_rerun_retains_failed_run_bytes_and_catalog(tmp_path):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            status = 500 if not requests else 200
            requests.append({"path": self.path, "status": status})
            body = b'{"status":"unavailable"}' if status == 500 else b'{"status":"ok"}'
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    target = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    target_thread = Thread(target=target.serve_forever, daemon=True)
    target_thread.start()
    try:
        async with scoped_storage(tmp_path, object_patterns=("smoke-plans/*",)) as (objects, _admin, bucket):
            async with isolated_runtime(tmp_path) as (settings, _processes, _queue, _unused, _owned):
                settings.storage = objects._settings.storage.model_copy(deep=True)
                projects = ProjectService(store=PostgresProjectStore(settings))
                await projects.initialize()
                project = await projects.create(ProjectCreateRequest(
                    project_key="smoke-assets", name="Smoke asset history",
                ))
                origin = f"http://127.0.0.1:{target.server_port}/health"
                assertion = SmokeAssertion(kind="status_code", target=origin, expected=200)
                plan = SmokeExecutionPlan(
                    title="Retain original HTTP failure", target_url=origin, project_scope=project.id,
                    cases=[SmokeCase(
                        title="GET health", case_type="api", assertions=[assertion],
                        steps=[SmokeStep(
                            title="GET health", step_type="api", assertions=[assertion],
                            api=SmokeApiStep(method="GET", url=origin, expected_status=200),
                        )],
                    )],
                )
                runtime = SmokeTestingModeRuntime(settings=settings, artifact_storage_service=objects)
                await runtime._plan_store.initialize()
                plan, warnings = await runtime._plan_store.save_plan_version(plan)
                assert warnings == []
                context = ToolExecutionContext(
                    session_id="smoke-assets-session", turn_id="smoke-assets-first", trace_id="smoke-assets",
                    user_message="Execute reviewed smoke plan", normalized_input="Execute reviewed smoke plan",
                    context_bundle={"project_id": project.id}, server_approval_granted=True,
                )
                arguments = {
                    "action": "execute_approved_plan", "plan_id": plan.plan_id, "plan_version": plan.version,
                }
                first = await runtime.handle(arguments, context)
                assert first["storage_warnings"] == []
                assert first["run_result"]["status"] == "failed"
                first_run_id = first["run_result"]["run_id"]
                first_uris = {key: first["run_result"]["rustfs_uris"][key] for key in RUN_ASSETS}
                original_bytes = {
                    key: (await objects.read_object_uri(uri))["content"] for key, uri in first_uris.items()
                }

                def original_row():
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute("SELECT * FROM agent_smoke_run_history WHERE run_id=%s", (first_run_id,))
                        return dict(cur.fetchone())

                retained_row = original_row()
                (tmp_path / "failed-run-assets-before.json").write_text(json.dumps({
                    "run_id": first_run_id, "assets": {
                        key: {"uri": first_uris[key], "size_bytes": len(raw),
                              "sha256": hashlib.sha256(raw).hexdigest()}
                        for key, raw in original_bytes.items()
                    },
                }, indent=2), encoding="utf-8")
                for key, raw in original_bytes.items():
                    (tmp_path / (key + ".original")).write_bytes(raw)

                # Rebuild the real runtime; reload the same approved ID/version
                # from PostgreSQL instead of altering its frozen definition.
                runtime = SmokeTestingModeRuntime(settings=settings, artifact_storage_service=objects)
                context.turn_id = "smoke-assets-second"
                second = await runtime.handle(arguments, context)
                assert second["storage_warnings"] == []
                assert second["run_result"]["status"] == "passed"
                assert second["run_result"]["run_id"] != first_run_id
                assert original_row() == retained_row
                second_uris = {key: second["run_result"]["rustfs_uris"][key] for key in RUN_ASSETS}
                for key, uri in first_uris.items():
                    current = (await objects.read_object_uri(uri))["content"]
                    assert current == original_bytes[key], (
                        "A later smoke run replaced an original failure asset", key,
                        hashlib.sha256(original_bytes[key]).hexdigest(), hashlib.sha256(current).hexdigest(),
                    )
                assert set(first_uris.values()).isdisjoint(second_uris.values())
                for key, expected in (("run_result_uri", first_run_id), ("evidence_manifest_uri", first_run_id)):
                    assert json.loads(original_bytes[key])["run_id"] == expected
                first_manifest = json.loads(original_bytes["evidence_manifest_uri"])
                assert first_manifest["case_results"][0]["evidence"][0]["status_code"] == 500
                second_manifest = json.loads((await objects.read_object_uri(second_uris["evidence_manifest_uri"]))["content"])
                assert second_manifest["run_id"] == second["run_result"]["run_id"]
                assert second_manifest["case_results"][0]["evidence"][0]["status_code"] == 200
                assert requests == [{"path": "/health", "status": 500}, {"path": "/health", "status": 200}]
                (tmp_path / "smoke-assets-verified.json").write_text(json.dumps({
                    "first_run_id": first_run_id, "second_run_id": second["run_result"]["run_id"],
                    "first_uris": first_uris, "second_uris": second_uris, "owned_bucket": bucket,
                    "original_catalog_row_unchanged": True, "original_asset_bytes_unchanged": True,
                    "actual_http": requests,
                }, indent=2), encoding="utf-8")
    finally:
        target.shutdown()
        target.server_close()
        target_thread.join(timeout=5)
        assert not target_thread.is_alive()
