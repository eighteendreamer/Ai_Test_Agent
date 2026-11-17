"""Real SDK/PG/RustFS source through authenticated ASGI history action.

Ports are explicitly injected; this does not stand in for configured main/CLI
startup, the immutable-release preflight or a real deployed supplier.
"""
import asyncio
from copy import deepcopy
import json
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from src.api.api_auth_middleware import APIAuthenticationMiddleware
from src.api.routes.reports import router
from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.application.report_service import ReportService
from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import live
from tests.test_ai_stream_controlled_case import (
    test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
)
from tests.test_framework_chat_models import TRANSPORTS


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_authenticated_original_history_action_retries_only_index_and_never_sdk(formal_harness, tmp_path, transport, monkeypatch):
    async def check(p):
        settings=p.h.settings.model_copy(deep=True)
        settings.database.postgres_perf_runs_table="ai_http_index_"+uuid4().hex
        store=PerfMetricsStore(settings)
        objects=p.h.policy._evidence._objects
        original=deepcopy(p.job)
        app=FastAPI()
        app.include_router(router,prefix="/api/v1")
        credential=uuid4().hex  # Ephemeral local fixture, never exported.
        app.add_middleware(APIAuthenticationMiddleware,api_token=credential,api_v1_prefix="/api/v1",app_env="test")
        def reader(enabled=True):
            return ReportService(store=p.h.store,tool_job_service=p.h.jobs,
                perf_metrics_store=PerfMetricsStore(settings) if enabled else None,
                artifact_storage_service=objects if enabled else None)
        url=f"/api/v1/reports/sessions/{original.session_id}/jobs/{original.id}/ai-stream-history"
        try:
            assert await store.initialize()
            app.state.report_service=reader()
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://owned-api") as client:
                assert (await client.post(url)).status_code==401
                client.headers["Authorization"]="Bearer "+credential
                page=(await client.get("/api/v1/reports?limit=100")).json()
                entry=next(v for v in page["items"] if v["session"]["id"]==original.session_id)
                assert entry["report_meta"]["ready"] and entry["report_meta"]["metrics_persistence"]["status"]=="not_configured"
                assert entry["ai_stream_history_action"] == {"session_id":original.session_id,
                    "tool_job_id":original.id,"source_kind":"ai_stream_sdk"}
                assert await store.list_ai_stream_reports(project_id=p.formal.project.id)==[]
                other_url=url.replace(original.session_id,p.s.h.session_id)
                assert p.s.h.session_id!=original.session_id
                assert (await client.post(other_url)).status_code==404
                app.state.report_service=reader(False)
                assert (await client.post(url)).status_code==404
                disabled=(await client.get("/api/v1/reports?limit=100")).json()
                assert all(row["ai_stream_history_action"] is None for row in disabled["items"])
                app.state.report_service=reader()
                save=PerfMetricsStore._save_ai_stream_report_sync
                with monkeypatch.context() as patch:
                    def lost(self,*args,**kwargs):
                        assert save(self,*args,**kwargs) is True
                        raise ConnectionError("Controlled HTTP index acknowledgement loss")
                    patch.setattr(PerfMetricsStore,"_save_ai_stream_report_sync",lost)
                    response=await client.post(url)
                    assert response.status_code==200
                    uncertain=response.json()
                    assert uncertain["status"]=="failed" and uncertain["retryable"]
                assert len(await store.list_ai_stream_reports(project_id=p.formal.project.id))==1
                app.state.report_service=reader()
                responses=await asyncio.gather(*(client.post(url) for _ in range(2)))
                assert all(r.status_code==200 and r.json()["status"]=="saved" and not r.json()["retryable"] for r in responses)
                history=await store.list_ai_stream_reports(project_id=p.formal.project.id)
                assert len(history)==1 and history[0]["run_id"]==original.id
                assert history[0]["metrics"]==original.output_payload["metrics"]
                again=(await client.get("/api/v1/reports?limit=100")).json()
                assert again==page
                assert await p.h.jobs.get_job(original.id)==original
                assert await p.s.calls.snapshot(p.s.binding)==p.ledger and len(p.sends)==5
                (tmp_path/"history-action-http.json").write_text(json.dumps({"transport":transport,
                    "unauthorized_status":401,"foreign_status":404,"disabled_status":404,
                    "uncertain":uncertain,"confirmed":[r.json() for r in responses],"history":history,
                    "original_report_meta":entry["report_meta"],"provider_calls":len(p.sends)},default=str,indent=2),encoding="utf-8")
        finally:
            with postgres_connect(settings) as conn,conn.cursor() as cur:
                cur.execute(f"DROP TABLE IF EXISTS {store._table}")
    await run_formal(formal_harness,tmp_path,transport,"approved",after_approved=check)
