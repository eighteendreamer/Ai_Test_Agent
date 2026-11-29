"""Inspect restored production main/CLI; no provider or release-verifier doubles.

Invoked as an isolated script so every src import resolves inside the exact
restored release. This checks assembly and empty-queue lifecycle, not SDK load.
"""
import asyncio
from dataclasses import fields
import json
from pathlib import Path
import sys


def case_writers(caps):
    # Same explicit execution boundary as the configuration contract (§822).
    excluded = {"controlled_case_repark_admission_available", "controlled_case_repark_writer_available"}
    assert all(getattr(caps, name) is False for name in excluded)
    return {field.name: getattr(caps, field.name) for field in fields(caps)
        if field.name.startswith("controlled_case") and field.name.endswith("_available")
        and field.name not in excluded}


def inspect_ports(app, *, source, load, history):
    from src.application.performance.perf_runner_service import PerfRunnerService
    from src.core.config import get_settings

    settings = get_settings()
    caps = app.state.framework_worker_capabilities
    tools = app.state.tool_runtime_service
    report = app.state.report_service
    assert caps is not None and caps.release_reference is not None
    assert caps.ai_stream_load_available is load
    assert caps.deepagents_available is load
    assert settings.deep_agents.new_turns_enabled is False
    assert settings.deep_agents.message_submission_policy is None
    assert settings.deep_agents.controlled_case_submission_policy is None
    dispatcher = app.state.agent_task_dispatcher
    assert dispatcher._framework_submission_loader is None
    assert dispatcher._controlled_case_submission._loader is None
    writers = case_writers(caps)
    assert writers and all(value is load for value in writers.values())
    runner = tools._ai_stream_load_runner
    assert (runner is not None) is load
    if load:
        assert isinstance(runner, PerfRunnerService)
        assert runner._models is app.state.model_runtime_service
        assert runner._jobs is app.state.tool_job_service
        assert runner._objects is app.state.artifact_storage_service
        assert runner._models._framework_model_call_policy is not None
        assert runner._settings is settings
    schema = app.state.tool_registry.get("performance-test-runner").input_schema
    assert ("ai_stream_load_ref" in schema["properties"]) is load
    assert "ai_stream_load_plan" not in schema["properties"]
    assert report.ai_stream_history_enabled is history
    assert report._store is app.state.store
    assert report._tool_job_service is app.state.tool_job_service
    if history:
        assert report._perf_metrics_store._settings is settings
        assert report._artifact_storage_service is app.state.artifact_storage_service
    else:
        assert report._perf_metrics_store is None and report._artifact_storage_service is None
    modules = [Path(module.__file__).resolve() for name, module in sys.modules.items()
        if (name == "src" or name.startswith("src.")) and getattr(module, "__file__", None)]
    assert modules and all(path.is_relative_to(source) for path in modules)
    channels = app.state.channel_config_store.list_all()
    public_channels = [app.state.channel_config_store.to_public(record) for record in channels]
    return {"release_reference": caps.release_reference.model_dump(mode="json"),
        "sdk_execution_available": load, "history_enabled": history,
        "new_admission_enabled": False, "all_src_imports_inside_restored_release": True,
        "mysql_preinitialized_components": list(settings.database.mysql_preinitialized_components),
        "channel_config_ids": [record.id for record in channels],
        "channel_public_statuses": [record.status for record in public_channels],
        "src_module_count": len(modules), "shared_original_ports": True}


async def probe(source, mode, profile):
    sys.path.insert(0, str(source / "Agent_Server"))
    from src.core.config import get_settings
    from src.main import app

    settings = get_settings()
    load, history = profile in {"load", "both"}, profile in {"history", "both"}
    assert settings.deep_agents.ai_stream_load_enabled is load
    assert settings.deep_agents.ai_stream_history_enabled is history
    if mode == "lifespan":
        import httpx

        async with app.router.lifespan_context(app):
            result = inspect_ports(app, source=source, load=load, history=history)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://owned-api") as client:
                listing = await client.get("/api/v1/reports")
                assert listing.status_code == 200 and listing.json()["items"] == []
                response = await client.post("/api/v1/reports/sessions/absent-session/jobs/absent-job/ai-stream-history")
                assert response.status_code == 404
                expected = "Original SDK report not found" if history else "SDK history action is not configured"
                assert response.json()["detail"] == expected
                result["history_http_source_lookup_enabled"] = history
    else:
        from src.cli.run_agent_v2_worker import _run

        options = {} if mode == "cli_configuration" else {
            "release_store": settings.deep_agents.release_store,
            "release_reference": settings.deep_agents.release_reference}
        assert mode in {"cli_configuration", "cli_release"}
        await _run(once=True, worker_id="sdk-restored-composition", **options)
        result = inspect_ports(app, source=source, load=load, history=history)
        delivered = app.state.agent_task_dispatcher._framework_capabilities
        assert delivered.release_reference == app.state.framework_worker_capabilities.release_reference
        assert delivered.ai_stream_load_available is load
        assert delivered.deepagents_available is load
        result["real_empty_queue_once"] = True
    print(json.dumps({"probe": "sdk_restored_main", "mode": mode, "profile": profile,
        "scope": "production providers and source verification; no model or Runner execution", **result}))


if __name__ == "__main__":
    asyncio.run(probe(Path(sys.argv[1]).resolve(), sys.argv[2], sys.argv[3]))
