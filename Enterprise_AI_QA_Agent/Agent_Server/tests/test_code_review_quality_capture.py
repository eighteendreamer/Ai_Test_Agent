"""Persisted code-review captures with real PG/Redis, SDK and a local model.

The object client and model answers are controlled; this is not RustFS or
provider quality acceptance, nor a substitute for the independent API/CLI gate.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import importlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest

from scripts.code_review_quality_gate import digest, evaluate, load_dataset, read_sources
from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.models.framework_model_call_policy import FrameworkModelCallPolicy, model_config_fingerprint
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from src.application.models.model_runtime_service import ModelRuntimeService
from src.application.skills.skill_runtime_service import SkillRuntimeService
from src.infrastructure.postgres_runtime import postgres_connect
from src.registry.agents import AgentRegistry
from src.registry.skills import SkillRegistry
from src.runtime.framework_message_stages import message_stage_table
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.schemas.framework_model_call import FrameworkModelBudget
from src.schemas.session import SessionStatus
from tests.test_artifact_storage_service import _RustFSClient
from tests.test_framework_approval_runtime import build_runtime
from tests.test_framework_context_runtime import context_project, harness, checkpoint_harness, projection_harness
from tests.test_framework_turn_context import assembly_components, build_assembly
from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload
from tests import test_framework_chat_models as providers


ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "tests/fixtures/code_review_quality_v1.json"
SOURCE = "src/application/deep_agents/read_only_backend.py"


def capture_module():
    return importlib.import_module("scripts.capture_code_review_quality")


@asynccontextmanager
async def completed_review(h, context_project, tmp_path, monkeypatch, *, measured=True):
    dataset = load_dataset(DATASET)
    case = dataset["cases"][0]
    project_root = tmp_path / "frozen-project"
    source = project_root / SOURCE
    source.parent.mkdir(parents=True)
    source.write_bytes(read_sources(case, ROOT)[SOURCE].encode("utf-8"))
    marker = {"dataset_sha256": digest(dataset), "case_id": case["case_id"],
        "files": {key: item["sha256"] for key, item in case["files"].items()},
        "environment_sha256": digest({"runtime": "local SDK fixture", "dependency_lock": h.binding.dependency_lock_sha256})}
    guidance = {"schema_version": 1, "scope": "cognitive_guidance_only",
        "summary": "The prefix decoder rejects split UTF-8; sampling also reads the whole file first.",
        "evidence_refs": [SOURCE + ":89-91", SOURCE + ":84"],
        "limitations": ["Controlled answer for capture integration; no real model quality score."]}
    original_reply = providers._reply

    def reply(transport):
        result = original_reply(transport)
        if len(requests) == 1:
            calls = [{"id": "historical-source", "name": "read_file", "args": {"file_path": "/" + SOURCE}}]
        else:
            tools = [item for item in requests[-1]["body"]["messages"] if item["role"] == "tool"]
            assert len(tools) == 1 and "sample.decode" in tools[0]["content"]
            calls = [{"id": "historical-guidance", "name": "FrameworkCognitiveResult", "args": guidance}]
        result["choices"][0].update(finish_reason="tool_calls", message={"role": "assistant", "content": "",
            "tool_calls": [{"id": item["id"], "type": "function", "function": {"name": item["name"],
                "arguments": json.dumps(item["args"])}} for item in calls]})
        if not measured:
            result.pop("usage", None)
        return result

    monkeypatch.setattr(providers, "_reply", reply)
    await h.tasks.finish(h.owner, status="completed", result_status="completed")
    session = await h.store.get_session(h.session_id)
    session.status = SessionStatus.idle
    session.project_id = context_project.project.id
    session.mode_key = "code_review"
    session.selected_agent = "code-review-agent"
    await h.store.save_session(session)
    h.sessions._project_service = context_project.service
    with providers._provider("openai_chat_completions") as (url, requests):
        config = providers._config("openai_chat_completions", url, key="fake")
        h.binding = make_binding(h.session_id, "quality-" + uuid4().hex, runtime_version="v2.2.0",
            model_config_fingerprint=model_config_fingerprint(config))
        h.calls = PostgresFrameworkModelCalls(h.settings)
        await h.calls.initialize()
        h.tables.extend([h.calls.budgets_table, h.calls.calls_table, h.calls.uploads_table])
        objects = ArtifactStorageService(h.settings)
        client = _RustFSClient()
        monkeypatch.setattr(objects, "_rustfs_client", lambda: client)
        policy = FrameworkModelCallPolicy(calls=h.calls, model_config_resolver=lambda _key: config,
            evidence=FrameworkModelEvidence(objects=objects))
        build_runtime(h, model_call_policy=policy, structured_output_enabled=True)
        h.runtime._deep_agent_read_only_filesystem_enabled = True
        models = ModelRuntimeService(SimpleNamespace(get_runtime_config=lambda _key: config), h.settings)
        h.runtime._model_runtime_service = models
        h.runtime._deep_agent_bound_runtime_adapter._model_resolver = models.resolve_langchain_chat_model
        parts = assembly_components(tmp_path, tools=h.registry)
        parts.agent_registry = AgentRegistry()
        parts.skill_registry = SkillRegistry()
        parts.skill_runtime_service = SkillRuntimeService(parts.skill_registry)
        parts.project_service = context_project.service
        h.runtime._turn_context_assembly = build_assembly(parts)
        h.sessions._runtime_service = h.runtime
        text = "Review the two file-sampling contracts in the frozen project."
        payload = make_payload().model_copy(update={"content": text, "mode_key": "code_review",
            "agent_key": "code-review-agent", "model_key": "fake", "context": {
                "project_source": {"source_type": "local", "root_path": str(project_root)}, "review_quality": marker}})
        command = make_command(h, h.binding).model_copy(update={"project_id": session.project_id})
        task = await h.tasks.submit_v2(command, payload, make_message(h, h.binding).model_copy(update={"content": text}),
            idempotency_key=uuid4().hex, model_budget=FrameworkModelBudget(max_calls=4, max_tokens=1_000_000,
                deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
                model_config_fingerprints={"fake": model_config_fingerprint(config)}))
        h.owner = await h.tasks.claim(task.id, worker_id="quality-capture", expected_binding=h.binding)
        await h.tasks.begin(h.owner, resource_id="quality-capture", fencing_token=1)
        monitor = asyncio.create_task(asyncio.Event().wait())
        try:
            result = await h.sessions.execute_claimed_message(h.owner, ownership_monitor=monitor)
            assert result.session.status.value == "completed" and len(requests) == 2
            await h.tasks.finish(h.owner, status="completed", result_status="completed")
            yield SimpleNamespace(h=h, dataset=dataset, case=case, task=task, objects=objects,
                requests=requests, guidance=guidance, source=source, marker=marker, client=client)
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
            await objects.close()


def originals(h):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        result = {}
        for table in (h.settings.database.postgres_agent_task_table, h.settings.database.postgres_snapshot_table,
            h.settings.database.postgres_message_table, h.settings.database.postgres_event_table,
            message_stage_table(h.settings), h.calls.calls_table, h.calls.budgets_table):
            cur.execute(f"SELECT * FROM {table} ORDER BY 1")
            result[table] = [dict(row) for row in cur.fetchall()]
        return result


@pytest.mark.asyncio
@pytest.mark.parametrize("measured", [True, False])
async def test_export_original_committed_review_and_exact_measurements(projection_harness, context_project, tmp_path, monkeypatch, measured):
    async with completed_review(projection_harness, context_project, tmp_path, monkeypatch, measured=measured) as item:
        h = item.h
        before = originals(h)
        exported = await capture_module().export_committed_review(h.settings, dataset=item.dataset,
            case_id=item.case["case_id"], task_id=item.task.id, session_id=h.session_id,
            objects=item.objects, capture_kind="local_synthetic")
        capture = exported["capture"]
        assert capture["result"] == item.guidance
        assert capture["configuration"]["model_config_sha256"] == h.binding.model_config_fingerprint
        assert capture["configuration"]["environment_sha256"] == item.marker["environment_sha256"]
        assert capture["measurements"]["model_calls"] == 2
        assert capture["measurements"]["input_tokens"] == (14 if measured else None)
        assert capture["measurements"]["output_tokens"] == (6 if measured else None)
        assert capture["origin"]["project_id"] == context_project.project.id
        assert capture["origin"]["root_task_id"] == item.task.id
        assert exported["observation"]["authoritative"] is False
        assert exported["observation"]["capture_sha256"] == digest(capture)
        assert exported["observation"]["output_tokens_by_call"] == ([3, 3] if measured else [None, None])
        assert originals(h) == before and len(item.requests) == 2
        item.source.unlink()  # Only the exact file created by this fixture.
        repeated = await capture_module().export_committed_review(h.settings, dataset=item.dataset,
            case_id=item.case["case_id"], task_id=item.task.id, session_id=h.session_id,
            objects=item.objects, capture_kind="local_synthetic")
        assert repeated["capture"] == capture and originals(h) == before and len(item.requests) == 2
        scored = evaluate(item.dataset, [capture], [], ROOT)
        assert scored["status"] == "partial" and scored["release_ready"] is False
        assert scored["capture_authentication"] == "not_performed"
        assert scored["cases"][0]["status"] == "pending_adjudication"
        assert scored["cases"][0]["origin"] == capture["origin"]
        assert scored["cases"][0]["measurements"] == capture["measurements"]


@pytest.mark.asyncio
async def test_capture_rejects_scoped_source_and_object_drift_without_writes(projection_harness, context_project, tmp_path, monkeypatch):
    async with completed_review(projection_harness, context_project, tmp_path, monkeypatch) as item:
        h = item.h
        exporter = capture_module().export_committed_review
        kwargs = dict(dataset=item.dataset, case_id=item.case["case_id"], task_id=item.task.id,
            session_id=h.session_id, objects=item.objects, capture_kind="local_synthetic")
        before = originals(h)
        with pytest.raises(ValueError):
            await exporter(h.settings, **{**kwargs, "session_id": "another-session"})
        with pytest.raises(ValueError):
            await exporter(h.settings, **{**kwargs, "case_id": "sample-boundary-after"})
        wrong = {**item.dataset, "dataset_id": "another-dataset"}
        with pytest.raises(ValueError):
            await exporter(h.settings, **{**kwargs, "dataset": wrong})
        exported = await exporter(h.settings, **kwargs)
        snapshot_id = exported["capture"]["origin"]["snapshot_id"]
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT graph_state FROM {h.settings.database.postgres_snapshot_table} WHERE id=%s", (snapshot_id,))
            original_state = cur.fetchone()["graph_state"]
            changed = {**original_state, "capture_test_corruption": True}
            cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} SET graph_state=%s::jsonb WHERE id=%s",
                (json.dumps(changed), snapshot_id))
        try:
            with pytest.raises(FrameworkMessageStageRecoveryRequired, match="snapshot changed"):
                await exporter(h.settings, **kwargs)
        finally:
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} SET graph_state=%s::jsonb WHERE id=%s",
                    (json.dumps(original_state), snapshot_id))
        call, *_ = (await h.calls.snapshot(h.binding)).calls
        bucket, key = item.objects._parse_rustfs_uri(call.request.storage_uri)
        content, content_type = item.client.objects[(bucket, key)]
        item.client.objects[(bucket, key)] = (b"corrupted-request-object", content_type)
        try:
            with pytest.raises(ValueError, match="digest"):
                await exporter(h.settings, **kwargs)
        finally:
            item.client.objects[(bucket, key)] = (content, content_type)
        selected, = [row for row in call.response_observations if row.observation_id == call.settled_response_id]
        bucket, key = item.objects._parse_rustfs_uri(selected.response.storage_uri)
        content, content_type = item.client.objects[(bucket, key)]
        item.client.objects[(bucket, key)] = (b"corrupted-response-object", content_type)
        try:
            with pytest.raises(ValueError, match="digest"):
                await exporter(h.settings, **kwargs)
        finally:
            item.client.objects[(bucket, key)] = (content, content_type)
        assert originals(h) == before and len(item.requests) == 2


@pytest.mark.asyncio
async def test_capture_cli_records_running_and_a_safe_failure(projection_harness, context_project, tmp_path, monkeypatch):
    import sys
    from src.core import config as config_module

    h = projection_harness
    module = capture_module()
    output = tmp_path / "capture-cli-failure"
    monkeypatch.setattr(config_module, "get_settings", lambda: h.settings)
    monkeypatch.setattr(sys, "argv", ["capture_code_review_quality", "--dataset", str(DATASET),
        "--case-id", "sample-boundary-before", "--task-id", "missing-task", "--session-id", h.session_id,
        "--capture-kind", "local_synthetic", "--output-root", str(output)])
    original_export = module.export_committed_review
    observed = []

    async def observed_export(*args, **kwargs):
        report, = output.glob("*/report.json")
        observed.append(json.loads(report.read_text())["status"])
        return await original_export(*args, **kwargs)

    monkeypatch.setattr(module, "export_committed_review", observed_export)
    assert await asyncio.to_thread(module.main) == 1
    assert observed == ["running"]
    report, = output.glob("*/report.json")
    saved = json.loads(report.read_text())
    assert saved["status"] == "failed" and saved["release_ready"] is False
    assert saved["operation"] == "capture_committed_review"
    assert saved["run_id"] == report.parent.name
    assert saved["capture_tool_sha256"] == hashlib.sha256(Path(module.__file__).read_bytes()).hexdigest()
