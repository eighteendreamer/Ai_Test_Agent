"""A queued old finalizer cannot overwrite a newer interrupting Turn."""
from __future__ import annotations

import hashlib
import json
import os
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis

from src.core.config import FrameworkMessageSubmissionPolicy
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.infrastructure.storage_utils import make_json_safe
from src.runtime.framework_message_stages import message_stage_table
from src.runtime.postgres_runtime_owner import runtime_owner_table
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.schemas.framework_model_call import FrameworkModelCallRecord
from src.schemas.framework_runtime_result import FrameworkRuntimeResultAsset
from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.settings import ModelConfigUpdateRequest
from tests import test_framework_chat_models as providers
from tests.test_code_review_execution_cli import (
    GUIDANCE, SOURCE, kill_review_at_gate, review_sql_gate, wait_review_expiry, wait_review_gate,
)
from tests.test_execution_worker_cli import child_environment, configure_live_rustfs, free_port, isolated_runtime, wait_api
from tests.test_framework_release_binding import current_source_release


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires isolated PostgreSQL/MySQL/RustFS/Redis and owned API/Worker processes")
FOLLOWUP = "REPLACE_QUEUED_RECOVERY: review this fixed project in a new Turn."
NEW_GUIDANCE = {**GUIDANCE, "summary": "The new review independently confirms the subtraction defect."}


@pytest.mark.asyncio
async def test_interrupting_input_cancels_admitted_recovery_without_overwriting_new_turn(
    tmp_path, current_source_release, monkeypatch,
    *, runtime_factory=isolated_runtime, maintenance_settings=None, object_bucket=None, worker_stream=None,
    stream_observer_url=None,
):
    source = tmp_path / "project" / "src" / "addition.py"
    source.parent.mkdir(parents=True)
    source.write_text(SOURCE, encoding="utf-8")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    original_reply = providers._reply

    def reply(transport):
        response = original_reply(transport)
        count = len(requests)
        assert count in {1, 2, 3, 4}
        response["id"] = "chatcmpl_recovery_followup_" + str(count)
        messages = requests[-1]["body"]["messages"]
        if count in {1, 3}:
            calls = [{"id": "old-read" if count == 1 else "new-read", "name": "read_file",
                "args": {"file_path": "/src/addition.py"}}]
        else:
            tool, = [row for row in messages if row["role"] == "tool"]
            assert tool["tool_call_id"] == ("old-read" if count == 2 else "new-read")
            assert "return left - right" in tool["content"]
            calls = [{"id": "old-guidance" if count == 2 else "new-guidance", "name": "FrameworkCognitiveResult",
                "args": GUIDANCE if count == 2 else NEW_GUIDANCE}]
        if count >= 3:
            assert len([row for row in messages if row["role"] == "user" and row["content"] == FOLLOWUP]) == 1
            assert not any(row["role"] == "tool" and row["tool_call_id"] == "old-read" for row in messages)
        response["choices"][0].update(finish_reason="tool_calls", message={"role": "assistant", "content": "",
            "tool_calls": [{"id": call["id"], "type": "function", "function": {
                "name": call["name"], "arguments": json.dumps(call["args"])}} for call in calls]})
        return response

    monkeypatch.setattr(providers, "_reply", reply)
    with providers._provider("openai_chat_completions") as (url, requests):
        async with runtime_factory(tmp_path) as (settings, processes, _run_queue, objects, owned_objects):
            maintenance = maintenance_settings if maintenance_settings is not None else settings
            release_store, reference = current_source_release
            reference_path = tmp_path / "recovery-followup-release.json"
            reference_path.write_text(reference.model_dump_json(), encoding="utf-8")
            settings.deep_agents.enabled = True
            settings.deep_agents.checkpoint_enabled = True
            settings.deep_agents.read_only_filesystem_enabled = True
            settings.deep_agents.governed_tools_enabled = True
            settings.deep_agents.structured_output_enabled = True
            settings.deep_agents.pilot_mode_keys = ["code_review"]
            settings.deep_agents.release_store = release_store
            settings.deep_agents.release_reference = reference_path
            settings.deep_agents.message_submission_policy = FrameworkMessageSubmissionPolicy(
                checkpoint_namespace="recovery-followup:v2", max_calls=4, max_tokens=1_000_000, deadline_seconds=300)
            settings.orchestration.turn_execution_lease_seconds = 20
            settings.orchestration.turn_execution_heartbeat_seconds = 2
            settings.orchestration.resource_default_lease_seconds = 20
            settings.orchestration.agent_task_v2_stream = worker_stream or "qa:test:" + uuid4().hex + ":recovery-followup:v2"
            settings.orchestration.agent_task_v2_consumer_group = "recovery-followup-" + uuid4().hex[:16]
            configure_live_rustfs(settings)
            settings.storage.rustfs_bucket = object_bucket or "recovery-followup-" + uuid4().hex[:16]
            models = MySQLModelConfigStore(settings)
            models.initialize()
            model = models.upsert(ModelConfigUpdateRequest(model_name="recovery-followup-local", provider="openai",
                transport="openai_chat_completions", base_url=url, api_key=uuid4().hex, is_active=True,
                use_provider_defaults=False, capability_overrides=ModelCapabilitiesOverride(streaming=False), max_output_tokens=2048))
            processes.env = child_environment(settings)
            port = free_port()
            api = processes.start("recovery-followup-api", "-m", "uvicorn", "src.main:app", "--host", "127.0.0.1", "--port", str(port))
            queue = RedisTaskQueue(settings.database.redis_url, stream=settings.orchestration.agent_task_v2_stream,
                group=settings.orchestration.agent_task_v2_consumer_group, socket_timeout_seconds=1)
            await queue.connect()
            try:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/api/v1", timeout=60) as client:
                    await wait_api(client, api)

                    async def post(path, body, expected):
                        response = await client.post(path, json=body)
                        assert response.status_code == expected, (response.status_code, response.text)
                        return response.json()

                    async def get(path):
                        response = await client.get(path)
                        assert response.status_code == 200, (response.status_code, response.text)
                        return response.json()

                    async def worker(name):
                        child = processes.start(name, "-m", "src.cli.run_agent_v2_worker", "--once", "--worker-id", name,
                            "--release-store", str(release_store), "--release-reference", str(reference_path))
                        assert await processes.wait(child, timeout=300) == 0

                    def task_row(task_id):
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (task_id,))
                            return dict(cur.fetchone())

                    def ledger(binding_id):
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'", (binding_id,))
                            return [row["record"] for row in cur.fetchall()]

                    def stage(task_id):
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE task_id=%s", (task_id,))
                            return cur.fetchone()["record"]

                    project = await post("/projects", {"project_key": "recovery-followup-" + uuid4().hex, "name": "Recovery followup fixture"}, 201)
                    session = await post("/sessions", {"mode_key": "code_review", "project_id": project["id"]}, 200)
                    body = {"content": "Review the fixed addition project.", "mode_key": "code_review", "agent_key": "code-review-agent", "model_key": model.key,
                        "context": {"project_source": {"source_type": "local", "root_path": str(source.parents[1])}},
                        "metadata": {"client_message_id": "original-review"}}
                    accepted = await post(f"/sessions/{session['id']}/messages", body, 202)
                    original = accepted["task"]
                    assert await PostgresTaskOutbox(settings).relay_once(queue, limit=10) == 1
                    async with review_sql_gate(maintenance, settings.database.postgres_event_table,
                        "INSERT", "NEW.type='snapshot.saved'") as blocker:
                        child = processes.start("recovery-followup-killed", "-m", "src.cli.run_agent_v2_worker", "--once",
                            "--worker-id", "recovery-followup-killed", "--release-store", str(release_store), "--release-reference", str(reference_path))
                        observed = await wait_review_gate(settings, child, blocker)
                        before_kill = stage(original["id"])
                        assert before_kill["phase"] == "runtime_submitted"
                        old_asset = FrameworkRuntimeResultAsset.model_validate(before_kill["source_manifest"]["runtime_result_asset"])
                        assert "snapshot_projection_commit" in before_kill["source_manifest"]
                        assert "application_projection_commit" not in before_kill["source_manifest"]
                        assert len(requests) == 2
                        old_ledger = ledger(original["runtime_binding"]["binding_id"])
                        assert len(old_ledger) == 2 and all(row["phase"] == "completed" for row in old_ledger)
                        await kill_review_at_gate(maintenance, processes, child, observed, blocker)
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute(f"SELECT * FROM {settings.database.postgres_snapshot_table} WHERE id=%s", (old_asset.runtime_result.snapshot.id,))
                        old_snapshot = make_json_safe(dict(cur.fetchone()))
                    await wait_review_expiry(settings, session["id"])
                    await worker("recovery-followup-admission")
                    original_terminal = task_row(original["id"])
                    assert original_terminal["status"] == "recovery_required" and original_terminal["attempt_no"] == 1
                    admitted_stage = stage(original["id"])
                    link, = admitted_stage["recoveries"]
                    assert link["resume_phase"] == "finalizing"
                    recovery = task_row(link["task_id"])
                    assert recovery["status"] == "queued" and recovery["attempt_no"] == 0
                    (tmp_path / "admitted-recovery-before-followup.json").write_text(json.dumps({"stage": admitted_stage,
                        "original_id": original["id"], "recovery_id": recovery["id"], "model_ledger": old_ledger,
                        "snapshot": old_snapshot, "blocked_backend": dict(observed)}, ensure_ascii=False, indent=2), encoding="utf-8")
                    future = (await post(f"/sessions/{session['id']}/messages", {**body, "content": FOLLOWUP,
                        "submit_mode": "queued", "interrupt_if_busy": True, "metadata": {"client_message_id": "replacement-review"}}, 202))["task"]
                    assert future["turn_id"] != original["turn_id"] and future["runtime_binding"]["binding_id"] != original["runtime_binding"]["binding_id"]
                    cancelled = task_row(recovery["id"])
                    assert cancelled["status"] == "cancelled" and cancelled["attempt_no"] == 0 and cancelled["attempt_id"] is None
                    assert cancelled["interrupt_requested"]
                    queued = task_row(future["id"])
                    assert queued["status"] == "queued" and queued["attempt_no"] == 0 and not queued["interrupt_requested"]
                    assert task_row(original["id"]) == original_terminal and stage(original["id"]) == admitted_stage
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute(f"SELECT execution_state FROM {runtime_owner_table(settings)} WHERE binding_id=%s", (original["runtime_binding"]["binding_id"],))
                        assert cur.fetchone()["execution_state"] == "interrupted"
                    assert await PostgresTaskOutbox(settings).relay_once(queue, limit=10) == 2
                    await worker("recovery-followup-cancelled-delivery")
                    assert len(requests) == 2 and task_row(recovery["id"]) == cancelled
                    assert task_row(future["id"]) == queued and stage(original["id"]) == admitted_stage
                    await worker("recovery-followup-new-turn")
                    finished = await get("/sessions/" + session["id"])
                    assert finished["status"] == "completed" and finished["metadata"]["control"]["last_turn_id"] == future["turn_id"]
                    latest, = await get(f"/sessions/{session['id']}/snapshots?include_graph_state=true&limit=1")
                    graph = latest["graph_state"]
                    assert graph["turn_id"] == future["turn_id"] and graph["model_response_summary"]["structured_result"] == NEW_GUIDANCE
                    current_users = [row for row in graph["framework_messages"] if row["type"] == "human" and row["data"]["content"] == FOLLOWUP]
                    assert len(current_users) == 1
                    assert not any(row["type"] == "tool" and row["data"]["tool_call_id"] == "old-read" for row in graph["framework_messages"])
                    events = await get(f"/sessions/{session['id']}/events/history?limit=500")
                    completions = [row for row in events if row["type"] == "turn.completed"]
                    assert len(completions) == 1 and completions[0]["turn_id"] == future["turn_id"]
                    future_terminal = task_row(future["id"])
                    assert future_terminal["status"] == "completed" and future_terminal["attempt_no"] == 1
                    future_ledger = ledger(future["runtime_binding"]["binding_id"])
                    assert len(future_ledger) == 2 and all(row["phase"] == "completed" for row in future_ledger)
                    assert len(requests) == 4 and ledger(original["runtime_binding"]["binding_id"]) == old_ledger
                    assert task_row(original["id"]) == original_terminal and task_row(recovery["id"]) == cancelled
                    assert stage(original["id"]) == admitted_stage
                    verified = {}
                    for row in [*old_ledger, *future_ledger]:
                        call = FrameworkModelCallRecord.model_validate(row)
                        wire, = call.wire_observations
                        assert wire.response_complete and wire.response_status_code == 200
                        for ref in (call.request, *[item.response for item in call.response_observations], wire.request, wire.response):
                            assert ref is not None
                            owned_objects.append(ref.storage_uri)
                            raw = (await objects.read_object_uri(ref.storage_uri))["content"]
                            assert len(raw) == ref.size_bytes and hashlib.sha256(raw).hexdigest() == ref.sha256
                            verified[ref.storage_uri] = ref.model_dump(mode="json")
                    assert len(verified) == 16
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} WHERE stream=%s ORDER BY id", (queue.stream,))
                        deliveries = [row["payload"] for row in cur.fetchall()]
                    assert len(deliveries) == 3
                    for index, delivery in enumerate(deliveries):
                        await queue.enqueue(delivery)
                        await worker("recovery-followup-replay-" + str(index))
                    assert len(requests) == 4 and not await queue.pending()
                    assert await get("/sessions/" + session["id"]) == finished
                    assert await get(f"/sessions/{session['id']}/events/history?limit=500") == events
                    assert task_row(original["id"]) == original_terminal and task_row(recovery["id"]) == cancelled
                    assert task_row(future["id"]) == future_terminal and stage(original["id"]) == admitted_stage
                    assert ledger(original["runtime_binding"]["binding_id"]) == old_ledger and ledger(future["runtime_binding"]["binding_id"]) == future_ledger
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute(f"SELECT * FROM {settings.database.postgres_snapshot_table} WHERE id=%s", (old_asset.runtime_result.snapshot.id,))
                        assert make_json_safe(dict(cur.fetchone())) == old_snapshot
                    probe = Redis.from_url(stream_observer_url or settings.database.redis_url, decode_responses=True)
                    try:
                        group, = [row for row in await probe.xinfo_groups(queue.stream) if row["name"] == queue.group]
                        info = await probe.xinfo_stream(queue.stream)
                        assert group["last-delivered-id"] == info["last-generated-id"]
                        assert await probe.xlen(queue.stream + ":dead_letter") == 0
                    finally:
                        await probe.aclose()
                    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
                    (tmp_path / "recovery-followup-evidence.json").write_text(json.dumps({
                        "scope": "local synthetic provider/project, real production API/independent CLI and storage",
                        "original_id": original["id"], "recovery_id": recovery["id"], "future_id": future["id"],
                        "original_binding": original["runtime_binding"]["binding_id"], "future_binding": future["runtime_binding"]["binding_id"],
                        "original_stage": admitted_stage, "old_snapshot": old_snapshot, "future_snapshot": latest,
                        "old_ledger": old_ledger, "future_ledger": future_ledger, "model_calls": len(requests),
                        "recovery_status": {key: cancelled[key] for key in ("status", "attempt_no", "attempt_id", "interrupt_requested")},
                        "terminal_row_sha256": {row["id"]: hashlib.sha256(json.dumps(row, sort_keys=True, default=str).encode()).hexdigest()
                            for row in (original_terminal, cancelled, future_terminal)},
                        "verified_objects": list(verified.values()), "events": events, "source_sha256": source_hash},
                        ensure_ascii=False, indent=2), encoding="utf-8")
            finally:
                await queue.close()
