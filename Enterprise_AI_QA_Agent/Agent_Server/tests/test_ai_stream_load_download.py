"""Actual load evidence uses the existing download and integrity contract."""
import asyncio
import hashlib
import json

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes.sessions import router
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_load import evidence_scope, freeze
from tests.test_ai_stream_load_tool import decide, prepare, resume, tool_scope, pytestmark
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_framework_model_policy import governed


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_actual_ai_load_artifact_download_rejects_same_size_corruption(harness, tmp_path, transport):
    with _provider(transport) as (url, sends):
        async with governed(harness, _config(transport, url)) as h, evidence_scope(h), tool_scope(h):
            await prepare(h, freeze(h))
            await decide(h)
            await resume(h)
            job = await h.jobs.get_job(h.proposal.job.id)
            artifacts = await h.jobs.list_artifacts(tool_job_id=job.id)
            assert len(artifacts) == 4 and {a.artifact_type for a in artifacts} == {"ai_stream_load_json",
                "performance_report_markdown", "performance_report_html", "performance_metrics_json"}
            artifact = next(a for a in artifacts if a.artifact_type == "ai_stream_load_json")
            objects = h.policy._evidence._objects
            original = await objects.read_object_uri(artifact.path)
            content = original["content"]
            (tmp_path / "original.json").write_bytes(content)
            app = FastAPI()
            app.include_router(router, prefix="/api/v1")
            app.state.session_service, app.state.tool_job_service = h.sessions, h.jobs
            app.state.artifact_storage_service, app.state.settings = objects, h.settings
            path = f"/api/v1/sessions/{h.session_id}/artifacts/{artifact.id}/content"
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://owned-app") as client:
                response = await client.get(path)
                assert response.status_code == 200 and response.content == content
                assert response.headers["content-type"].startswith("application/json")
                assert "filename*=UTF-8''" in response.headers["content-disposition"]
                created = await client.post("/api/v1/sessions", json={"title": "Owned foreign session"})
                assert created.status_code == 200, created.text
                foreign_id = created.json()["id"]
                forbidden = await client.get(path.replace(h.session_id, foreign_id))
                assert forbidden.status_code == 404
                # Change only this fixture's own object after exporting the
                # original bytes. All model response originals stay untouched.
                corrupted = content.replace(b'"schema_version": 1', b'"schema_version": 9', 1)
                assert len(corrupted) == len(content) and corrupted != content
                assert json.loads(corrupted)["schema_version"] == 9
                assert original["object_name"].startswith(h.session_id + "/")
                await asyncio.to_thread(objects._put_object, content=corrupted,
                    bucket_name=original["bucket"], object_name=original["object_name"], content_type="application/json")
                (tmp_path / "corrupted.json").write_bytes(corrupted)
                rejected = await client.get(path)
                (tmp_path / "download-outcome.json").write_text(json.dumps({
                    "original_sha256": hashlib.sha256(content).hexdigest(),
                    "corrupted_sha256": hashlib.sha256(corrupted).hexdigest(),
                    "size_bytes": len(content), "http_status": rejected.status_code}), encoding="utf-8")
                assert rejected.status_code == 409, "Same-size altered load evidence was served as original"
            assert len(sends) == 3 and (await h.calls.snapshot(h.binding)).reserved_calls == 3
