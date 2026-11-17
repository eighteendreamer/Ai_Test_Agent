"""Opt-in SDK composition; release verification/ports are explicit E0 doubles."""
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI
import httpx
import pytest

from src.api.routes.reports import router
from src.application.performance.perf_runner_service import PerfRunnerService
from src.application.report_service import ReportService
from src.core.config import DeepAgentsConfig, Settings
from src.registry.tools import ToolRegistry
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from tests.test_controlled_case_execution_configuration import configured, original_capabilities
from tests.test_ai_stream_history_consumer import source


def settings_for(tmp_path, *, load=False, history=False):
    return Settings(deep_agents=configured(tmp_path, ai_stream_load_enabled=load, ai_stream_history_enabled=history))


def test_sdk_execution_and_history_are_separate_default_off_switches():
    config = DeepAgentsConfig()
    assert config.ai_stream_load_enabled is False and config.ai_stream_history_enabled is False


@pytest.mark.parametrize("changes", [{"enabled":False}, {"checkpoint_enabled":False},
    {"governed_tools_enabled":False}, {"controlled_case_execution_enabled":False},
    {"release_store":None,"release_reference":None}])
def test_sdk_execution_cannot_be_configured_without_formal_governance_and_release(tmp_path, changes):
    with pytest.raises(ValueError):
        configured(tmp_path, ai_stream_load_enabled=True, **changes)


def test_history_requires_a_release_but_can_remain_on_with_execution_and_admission_closed(tmp_path):
    with pytest.raises(ValueError):
        DeepAgentsConfig(ai_stream_history_enabled=True)
    config = configured(tmp_path, ai_stream_history_enabled=True, controlled_case_execution_enabled=False,
        enabled=False, checkpoint_enabled=False, governed_tools_enabled=False, new_turns_enabled=False)
    assert config.ai_stream_history_enabled and not config.ai_stream_load_enabled


def test_verified_configuration_enables_only_the_explicit_sdk_capability(tmp_path, monkeypatch):
    config = configured(tmp_path, ai_stream_load_enabled=True)
    original = original_capabilities()
    monkeypatch.setattr(FrameworkWorkerCapabilities, "from_release", lambda *args, **kwargs: original)
    actual = FrameworkWorkerCapabilities.from_configuration(config)
    assert actual.ai_stream_load_available and not original.ai_stream_load_available
    assert config.new_turns_enabled is False and config.message_submission_policy is None
    assert not config.ai_stream_history_enabled


@pytest.mark.parametrize("missing", ["release", "formal", "framework"])
def test_direct_sdk_capability_cannot_bypass_the_original_verified_prerequisites(missing):
    caps = replace(original_capabilities(), controlled_case_available=True)
    caps = replace(caps, **{"release_reference":None} if missing == "release" else
        {"controlled_case_available":False} if missing == "formal" else {"deepagents_available":False})
    with pytest.raises(ValueError):
        caps.with_ai_stream_load(enabled=True)


def test_configured_registry_adds_only_the_reviewed_short_reference_and_keeps_http_shape():
    before = ToolRegistry().get("performance-test-runner").model_dump(mode="json")
    enabled = ToolRegistry(ai_stream_load_enabled=True).get("performance-test-runner").model_dump(mode="json")
    from src.application.performance.ai_stream_load import AIStreamLoadReference
    assert enabled["input_schema"]["properties"].pop("ai_stream_load_ref") == AIStreamLoadReference.model_json_schema()
    assert enabled == before
    assert "ai_stream_load_plan" not in before["input_schema"]["properties"]
    assert ToolRegistry().get("performance-test-runner").model_dump(mode="json") == before


def test_runner_factory_uses_the_original_model_jobs_objects_and_capability(tmp_path):
    s = settings_for(tmp_path, load=True)
    models, jobs, objects = SimpleNamespace(_framework_model_call_policy=object()), object(), SimpleNamespace(enabled=True)
    caps = replace(original_capabilities(), controlled_case_available=True, ai_stream_load_available=True)
    runner = PerfRunnerService.from_ai_stream_configuration(s, model_runtime_service=models,
        tool_job_service=jobs, artifact_storage_service=objects, framework_capabilities=caps)
    assert isinstance(runner, PerfRunnerService) and runner._models is models
    assert runner._jobs is jobs and runner._objects is objects
    assert runner._settings is s


@pytest.mark.parametrize("missing", ["capability", "objects", "policy", "jobs"])
def test_runner_cannot_be_advertised_without_its_assembled_ports(tmp_path, missing):
    s = settings_for(tmp_path, load=True)
    values = dict(model_runtime_service=SimpleNamespace(_framework_model_call_policy=object()),
        tool_job_service=object(), artifact_storage_service=SimpleNamespace(enabled=True),
        framework_capabilities=replace(original_capabilities(), controlled_case_available=True, ai_stream_load_available=True))
    if missing == "capability": values["framework_capabilities"] = original_capabilities()
    elif missing == "objects": values["artifact_storage_service"].enabled = False
    elif missing == "policy": values["model_runtime_service"]._framework_model_call_policy = None
    else: values["tool_job_service"] = None
    with pytest.raises(ValueError):
        PerfRunnerService.from_ai_stream_configuration(s, **values)


def test_default_runner_factory_does_not_construct_any_execution_port(tmp_path):
    s = settings_for(tmp_path)
    assert PerfRunnerService.from_ai_stream_configuration(s, model_runtime_service=None,
        tool_job_service=None, artifact_storage_service=None, framework_capabilities=None) is None


def test_container_wires_the_opt_in_history_source_and_registry_without_loading_a_model(tmp_path):
    from src.containers import AppContainer
    s = settings_for(tmp_path, history=True)
    container = AppContainer()
    container.settings.override(s)
    report = container.report_service(framework_capabilities=original_capabilities())
    assert report.ai_stream_history_enabled
    assert report._perf_metrics_store._settings is s and report._store is container.session_store()
    assert report._tool_job_service is container.tool_job_service()
    assert report._artifact_storage_service is container.artifact_storage_service()
    assert "ai_stream_load_ref" not in container.tool_registry().get("performance-test-runner").input_schema["properties"]


@pytest.mark.parametrize("missing", ["release", "objects"])
def test_history_factory_refuses_unverified_or_unreadable_sources(tmp_path, missing):
    values = dict(settings=settings_for(tmp_path, history=True), store=object(), tool_job_service=object(),
        artifact_storage_service=SimpleNamespace(enabled=missing != "objects"),
        framework_capabilities=None if missing == "release" else original_capabilities())
    with pytest.raises(ValueError):
        ReportService.from_configuration(**values)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["configuration", "command_line"])
async def test_cli_applies_the_same_sdk_policy_after_capturing_configuration(tmp_path, monkeypatch, entry):
    from src.cli import run_agent_v2_worker as cli
    s = settings_for(tmp_path, load=True)
    captured = []
    def verified(*args, **kwargs):
        s.deep_agents.ai_stream_load_enabled = False
        return original_capabilities()
    @asynccontextmanager
    async def lifespan(app): yield
    class Queue:
        def __init__(self, *args, **kwargs): self.stream=kwargs["stream"]
        async def connect(self): pass
        async def close(self): pass
    class Worker:
        @classmethod
        def from_settings(cls, *args, **kwargs): return cls()
        async def run_once(self):
            assert len(captured)==1 and captured[0].ai_stream_load_available
        def stop(self): pass
    monkeypatch.setattr(cli, "get_settings", lambda:s)
    monkeypatch.setattr(cli, "app", SimpleNamespace(state=SimpleNamespace(agent_task_dispatcher=SimpleNamespace(
        set_framework_capabilities=captured.append)),router=SimpleNamespace(lifespan_context=lifespan)))
    monkeypatch.setattr(FrameworkWorkerCapabilities,"from_release",verified)
    monkeypatch.setattr(cli,"RedisTaskQueue",Queue)
    monkeypatch.setattr(cli,"RedisTaskWorker",Worker)
    options = dict(release_store=tmp_path,release_reference=s.deep_agents.release_reference) if entry=="command_line" else {}
    await cli._run(once=True,worker_id="sdk-policy-probe",**options)


@pytest.mark.asyncio
async def test_default_history_action_is_not_public_and_get_never_writes():
    p=source()
    report=ReportService(store=p.sessions,tool_job_service=p.jobs)
    app=FastAPI()
    app.include_router(router,prefix="/api/v1")
    app.state.report_service=report
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://owned") as client:
        assert (await client.post(f"/api/v1/reports/sessions/{p.session.id}/jobs/{p.job.id}/ai-stream-history")).status_code==404
    p.sessions.get_session.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["saved", "unconfirmed", "foreign"])
async def test_explicit_history_http_action_returns_separate_receipt_without_rewriting_report(outcome):
    p=source()
    before=deepcopy(p.job)
    p.metrics.save_ai_stream_report.return_value=outcome!="unconfirmed"
    if outcome=="foreign": p.job.session_id="other-session"
    report=ReportService(store=p.sessions,tool_job_service=p.jobs,perf_metrics_store=p.metrics,artifact_storage_service=p.objects)
    app=FastAPI()
    app.include_router(router,prefix="/api/v1")
    app.state.report_service=report
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://owned") as client:
        response=await client.post(f"/api/v1/reports/sessions/{p.session.id}/jobs/{p.job.id}/ai-stream-history")
    if outcome=="foreign":
        assert response.status_code==404
        p.objects.read_object_uri.assert_not_awaited()
        p.metrics.save_ai_stream_report.assert_not_awaited()
    else:
        assert response.status_code==200
        assert response.json()["status"]==("saved" if outcome=="saved" else "failed")
        assert response.json()["retryable"]==(outcome=="unconfirmed")
        assert p.job==before and p.job.output_payload["metrics_persistence"]["status"]=="not_configured"
