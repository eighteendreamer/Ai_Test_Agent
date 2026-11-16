"""Actual approved SDK stages -> shared reports listing/download/replay."""
import json

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes.reports import router as reports_router
from src.api.routes.sessions import router as sessions_router
from src.application.report_service import ReportService
from src.application.runtime.tool_runtime_service import ToolExecutionContext, ToolRuntimeService
from src.runtime.execution_context import framework_owner_scope
from src.schemas.tool_runtime import ModelToolCall
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_load import evidence_scope, freeze
from tests.test_ai_stream_load_tool import KEY, decide, prepare, resume, tool_scope, pytestmark
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_framework_model_policy import governed


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("status", [200, 503])
async def test_approved_stages_reach_original_report_api_and_download_without_resending(harness, tmp_path, transport, status):
    with _provider(transport, status=status) as (url, sends):
        async with governed(harness, _config(transport, url)) as h, evidence_scope(h), tool_scope(h, runtime_port=True):
            session = await h.store.get_session(h.session_id)
            session.mode_key = "performance_testing"
            await h.store.save_session(session)
            plan = freeze(h)
            arguments = await prepare(h, plan)
            await decide(h)
            await resume(h)
            job = await h.jobs.get_job(h.proposal.job.id)
            kinds = [row["type"] for row in job.output_payload["artifacts"]]
            assert sorted(kinds) == sorted(["ai_stream_load_json", "performance_report_markdown",
                "performance_report_html", "performance_metrics_json"]), "Approved AI load has no shared report artifacts"
            expected = "baseline" if status == 200 else "inconclusive"
            assert job.output_payload["verdict"] == expected
            assert job.output_payload["metrics_persistence"]["status"] == "not_configured"
            assert job.output_payload["run_id"] == job.id
            assert job.output_payload["metrics"]["ai_stream_load"]["plan_sha256"] == plan.fingerprint
            assert len(job.output_payload["metrics"]["ai_stream_load"]["stages"]) == (2 if status == 200 else 1)
            assert job.output_payload["metrics"]["ai_stream_load"]["unattempted_sample_count"] == (0 if status == 200 else 2)
            assert "AI 逐级负载" in job.output_payload["report_markdown"]
            app = FastAPI()
            app.include_router(reports_router, prefix="/api/v1")
            app.include_router(sessions_router, prefix="/api/v1")
            app.state.session_service, app.state.tool_job_service = h.sessions, h.jobs
            app.state.artifact_storage_service, app.state.settings = h.policy._evidence._objects, h.settings
            app.state.report_service = ReportService(store=h.store, tool_job_service=h.jobs)
            originals = {}
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://owned-report") as client:
                response = await client.get("/api/v1/reports")
                assert response.status_code == 200
                entry = next(row for row in response.json()["items"] if row["session"]["id"] == h.session_id)
                assert entry["report_meta"]["ready"] and entry["report_meta"]["tool_job_id"] == job.id
                assert entry["report_meta"]["verdict"] == expected
                for artifact in entry["artifacts"]:
                    response = await client.get(f"/api/v1/sessions/{h.session_id}/artifacts/{artifact['id']}/content")
                    assert response.status_code == 200
                    originals[artifact["artifact_type"]] = response.content
                document = json.loads(originals["performance_metrics_json"])
                assert document["metrics"] == job.output_payload["metrics"] and document["verdict"] == expected
                assert originals["performance_report_markdown"].decode() == job.output_payload["report_markdown"]
                assert originals["performance_report_html"].decode() == job.output_payload["report_html"]
                assert json.loads(originals["ai_stream_load_json"])["plan_sha256"] == plan.fingerprint
                # New reader, same durable Job/artifacts; no execution services.
                app.state.report_service = ReportService(store=h.store, tool_job_service=h.jobs)
                restored = await client.get("/api/v1/reports")
                assert restored.json() == (await client.get("/api/v1/reports")).json()
                assert next(row for row in restored.json()["items"] if row["session"]["id"] == h.session_id) == entry
            ledger = await h.calls.snapshot(h.binding)
            fresh = ToolRuntimeService(tool_job_service=h.jobs)
            fresh._handlers[KEY] = lambda *_: pytest.fail("Report replay re-executed the approved SDK workload")
            with framework_owner_scope(h.owner.runtime_owner):
                replayed = await fresh.execute(h.tool_registry.get(KEY), ModelToolCall(id=job.call_id,
                    name=KEY, arguments=arguments), ToolExecutionContext(session_id=h.session_id, turn_id=h.binding.turn_id,
                    trace_id="report-only-replay", user_message="report", normalized_input="report",
                    context_bundle={}, tool_job_id=job.id))
            assert replayed.output["metrics"] == job.output_payload["metrics"]
            assert await h.calls.snapshot(h.binding) == ledger
            assert len(sends) == ledger.reserved_calls == (3 if status == 200 else 1)
            for kind, content in originals.items():
                extension = ".html" if kind.endswith("html") else ".md" if kind.endswith("markdown") else ".json"
                (tmp_path / (kind + extension)).write_bytes(content)
            (tmp_path / "report-outcome.json").write_text(json.dumps({"transport": transport, "http_status": status,
                "verdict": expected, "model_calls": len(sends), "types": kinds, "metrics": document["metrics"],
                "report_meta": entry["report_meta"]}, indent=2), encoding="utf-8")
