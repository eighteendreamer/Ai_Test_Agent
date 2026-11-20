"""Code-review file evidence through production API and an independent v2 CLI.

This is an official-framework/local synthetic-model integration contract,
not a real-provider review quality benchmark.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis

from src.core.config import FrameworkMessageSubmissionPolicy
from src.application.deep_agents import DeepAgentRuntimeAdapter
from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.application.deep_agents.framework_transcript import serialize_messages
from src.application.deep_agents.native_terminal import collect_native_terminal
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.storage_utils import make_json_safe
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.framework_event_completion import original_checkpoint_source
from src.runtime.framework_message_stages import FrameworkMessageStages, message_stage_table
from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
from src.runtime.postgres_session_store import PostgresSessionStore
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.framework_graph_input import parse_graph_input_asset
from src.schemas.runtime_binding import RuntimeBinding, RuntimeExecutionOwner
from src.schemas.framework_model_call import FrameworkModelCallRecord
from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.settings import ModelConfigUpdateRequest
from tests import test_framework_chat_models as providers
from tests.test_execution_worker_cli import child_environment, configure_live_rustfs, free_port, isolated_runtime, wait_api
from tests.test_framework_release_binding import current_source_release


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires isolated PostgreSQL/MySQL/RustFS/Redis and owned API/Worker processes")
PRIVATE = "SYNTHETIC_CODE_REVIEW_PRIVATE_CONTENT"
SOURCE = "def add(left, right):\n    return left - right\n"
GUIDANCE = {"schema_version": 1, "scope": "cognitive_guidance_only",
    "summary": "add subtracts its operands; the addition contract is violated.",
    "evidence_refs": ["src/addition.py:2"], "limitations": ["Synthetic protocol fixture; not a model quality score."]}



@asynccontextmanager
async def review_sql_gate(settings, table, trigger_event, condition):
    """Owned test DB barrier; the trigger returns the original row unchanged."""
    function = "qa_review_gate_" + uuid4().hex[:12]
    lock_key = int(uuid4().hex[:14], 16)
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute(f"""CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF {condition} THEN
                    PERFORM pg_advisory_xact_lock({lock_key}::bigint);
                END IF;
                RETURN NEW;
            END $$""")
        cur.execute(f"CREATE TRIGGER review_asset_gate BEFORE {trigger_event} ON {table} "
            f"FOR EACH ROW EXECUTE FUNCTION {function}()")
    try:
        with postgres_connect(settings) as blocker, blocker.cursor() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s::bigint)", (lock_key,))
            cur.execute("SELECT pg_backend_pid() AS pid")
            yield cur.fetchone()["pid"]
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TRIGGER review_asset_gate ON {table}")
            cur.execute(f"DROP FUNCTION {function}()")


async def wait_review_gate(settings, child, blocker_pid, *, timeout_seconds=120):
    async with asyncio.timeout(timeout_seconds):
        while True:
            assert child.poll() is None, "Worker exited before the SQL boundary; see preserved stderr"
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute("SELECT pid,wait_event FROM pg_stat_activity WHERE datname=current_database() "
                    "AND state='active' AND wait_event='advisory' AND %s=ANY(pg_blocking_pids(pid))", (blocker_pid,))
                observed = cur.fetchone()
            if observed is not None:
                return observed
            await asyncio.sleep(.05)


async def kill_review_at_gate(settings, processes, child, observed, blocker_pid):
    child.kill()
    assert await processes.wait(child, timeout=15) != 0
    # A Windows process exit may leave the exact blocked owned backend alive.
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT pg_terminate_backend(pid) AS stopped FROM pg_stat_activity "
            "WHERE pid=%s AND datname=current_database() AND wait_event='advisory' "
            "AND %s=ANY(pg_blocking_pids(pid))", (observed["pid"], blocker_pid))
        row = cur.fetchone()
        assert row is None or row["stopped"] is True
    async with asyncio.timeout(15):
        while True:
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute("SELECT 1 FROM pg_stat_activity WHERE pid=%s AND datname=current_database()", (observed["pid"],))
                if cur.fetchone() is None:
                    return
            await asyncio.sleep(.05)


async def wait_review_expiry(settings, session_id):
    async with asyncio.timeout(45):
        while True:
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT COALESCE((metadata->>'turn_lease_expires_at')::timestamptz<=clock_timestamp(),TRUE) AS expired "
                    f"FROM {settings.database.postgres_session_table} WHERE id=%s", (session_id,))
                if cur.fetchone()["expired"]:
                    return
            await asyncio.sleep(.1)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["complete", "asset_gap", "after_asset", "after_snapshot", "final_transaction", "projected", "snapshot_second_loss"])
async def test_code_review_reads_fixed_project_and_preserves_evidence_through_production_cli(
    tmp_path, current_source_release, monkeypatch, boundary,
    *, runtime_factory=isolated_runtime, maintenance_settings=None, object_bucket=None, worker_stream=None,
    stream_observer_url=None,
):
    project_root = tmp_path / "fixed-project"
    source = project_root / "src" / "addition.py"
    source.parent.mkdir(parents=True)
    source.write_text(SOURCE, encoding="utf-8")
    private = project_root / "secrets" / ".hidden" / "settings.txt"
    private.parent.mkdir(parents=True)
    private.write_text(PRIVATE, encoding="utf-8")
    source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    original_reply = providers._reply
    observed_file_evidence = []

    def reply(transport):
        response = original_reply(transport)
        response["id"] = f"chatcmpl_code_review_{len(requests)}"
        if len(requests) == 1:
            calls = [
                {"id": "read-addition", "name": "read_file", "args": {"file_path": "/src/addition.py"}},
                {"id": "read-denied", "name": "read_file", "args": {"file_path": "/secrets/.hidden/settings.txt"}},
            ]
        else:
            tools = {row["tool_call_id"]: row for row in requests[-1]["body"]["messages"] if row["role"] == "tool"}
            assert set(tools) == {"read-addition", "read-denied"}, tools
            assert "return left - right" in tools["read-addition"]["content"]
            assert "permission denied" in tools["read-denied"]["content"]
            assert PRIVATE not in json.dumps(requests)
            observed_file_evidence.append(tools)
            calls = [{"id": "review-guidance", "name": "FrameworkCognitiveResult", "args": GUIDANCE}]
        response["choices"][0].update(finish_reason="tool_calls", message={"role": "assistant", "content": "",
            "tool_calls": [{"id": call["id"], "type": "function", "function": {
                "name": call["name"], "arguments": json.dumps(call["args"])}} for call in calls]})
        return response

    monkeypatch.setattr(providers, "_reply", reply)
    with providers._provider("openai_chat_completions") as (url, requests):
        async with runtime_factory(tmp_path) as (settings, processes, _run_queue, objects, owned_objects):
            maintenance = maintenance_settings if maintenance_settings is not None else settings
            release_store, reference = current_source_release
            reference_path = tmp_path / "code-review-release.json"
            reference_path.write_text(reference.model_dump_json(), encoding="utf-8")
            settings.deep_agents.enabled = True
            settings.deep_agents.checkpoint_enabled = True
            settings.deep_agents.new_turns_enabled = True
            settings.deep_agents.read_only_filesystem_enabled = True
            settings.deep_agents.governed_tools_enabled = True
            settings.deep_agents.structured_output_enabled = True
            settings.deep_agents.pilot_mode_keys = ["code_review"]
            settings.deep_agents.release_store = release_store
            settings.deep_agents.release_reference = reference_path
            settings.deep_agents.message_submission_policy = FrameworkMessageSubmissionPolicy(
                checkpoint_namespace="code-review-cli:v2", max_calls=4, max_tokens=1_000_000, deadline_seconds=300)
            settings.orchestration.turn_execution_lease_seconds = 20
            settings.orchestration.turn_execution_heartbeat_seconds = 2
            settings.orchestration.resource_default_lease_seconds = 20
            settings.orchestration.agent_task_v2_consumer_group = "code-review-" + uuid4().hex[:16]
            settings.orchestration.agent_task_v2_stream = worker_stream or "qa:test:" + uuid4().hex + ":review:v2"
            configure_live_rustfs(settings)
            settings.storage.rustfs_bucket = object_bucket or "review-" + uuid4().hex[:20]
            models = MySQLModelConfigStore(settings)
            models.initialize()
            model = models.upsert(ModelConfigUpdateRequest(model_name="code-review-local-cli", provider="openai",
                transport="openai_chat_completions", base_url=url, api_key=uuid4().hex, is_active=True,
                use_provider_defaults=False, capability_overrides=ModelCapabilitiesOverride(streaming=False),
                max_output_tokens=2048))
            processes.env = child_environment(settings)
            port = free_port()
            api = processes.start("code-review-api", "-m", "uvicorn", "src.main:app", "--host", "127.0.0.1", "--port", str(port))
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

                    async def detail(session_id):
                        response = await client.get("/sessions/" + session_id)
                        assert response.status_code == 200, (response.status_code, response.text)
                        return response.json()

                    project = await post("/projects", {"project_key": "review-" + uuid4().hex,
                        "name": "Fixed code-review CLI fixture"}, 201)
                    session = await post("/sessions", {"title": "Read-only review", "mode_key": "code_review",
                        "project_id": project["id"], "preferred_model": model.key, "selected_agent": "code-review-agent"}, 200)
                    accepted = await post(f"/sessions/{session['id']}/messages", {
                        "content": "Review the fixed addition project and cite its source lines.",
                        "mode_key": "code_review", "agent_key": "code-review-agent", "model_key": model.key,
                        "context": {"project_source": {"source_type": "local", "root_path": str(project_root)}},
                        "metadata": {"client_message_id": "fixed-code-review"}}, 202)
                    task = accepted["task"]
                    assert task["operation"] == "message" and task["runtime_binding"]["runtime_kind"] == "deepagents"
                    assert not requests
                    await PostgresTaskOutbox(settings).relay_once(queue, limit=10)

                    async def worker(name):
                        child = processes.start(name, "-m", "src.cli.run_agent_v2_worker", "--once", "--worker-id", name,
                            "--release-store", str(release_store), "--release-reference", str(reference_path))
                        assert await processes.wait(child, timeout=300) == 0

                    oracle = None
                    terminal_origin = None
                    partial_rows = None
                    terminal_lost = None
                    late_owner = None
                    if boundary != "complete":
                        stage_table = message_stage_table(settings)
                        gate_boundary = "after_snapshot" if boundary == "snapshot_second_loss" else boundary
                        table = {"asset_gap": stage_table, "after_asset": settings.database.postgres_snapshot_table,
                            "projected": settings.database.postgres_agent_task_table,
                            "after_snapshot": settings.database.postgres_event_table, "final_transaction": settings.database.postgres_event_table}[gate_boundary]
                        trigger_event = {"asset_gap": "UPDATE OF record", "after_asset": "INSERT", "projected": "UPDATE OF status",
                            "after_snapshot": "INSERT", "final_transaction": "INSERT"}[gate_boundary]
                        condition = {"asset_gap": "NOT (OLD.record->'source_manifest' ? 'runtime_result_asset') AND NEW.record->'source_manifest' ? 'runtime_result_asset'",
                            "after_asset": "TRUE", "projected": "NEW.operation='message' AND NEW.status='completed'",
                            "after_snapshot": "NEW.type='snapshot.saved'", "final_transaction": "NEW.type='turn.completed'"}[gate_boundary]
                        async with review_sql_gate(maintenance, table, trigger_event, condition) as blocker_pid:
                            child = processes.start("code-review-killed", "-m", "src.cli.run_agent_v2_worker", "--once",
                                "--worker-id", "code-review-killed", "--release-store", str(release_store),
                                "--release-reference", str(reference_path))
                            observed = await wait_review_gate(settings, child, blocker_pid)
                            with postgres_connect(settings) as conn, conn.cursor() as query:
                                query.execute(f"SELECT record FROM {stage_table} WHERE task_id=%s", (task["id"],))
                                original_stage = query.fetchone()["record"]
                                assert original_stage["phase"] == ("projected" if boundary == "projected" else "runtime_submitted")
                                original_asset = original_stage["source_manifest"].get("runtime_result_asset")
                                assert (original_asset is None) == (boundary == "asset_gap")
                                if boundary in {"after_snapshot", "final_transaction", "snapshot_second_loss"}:
                                    assert "snapshot_projection_commit" in original_stage["source_manifest"]
                                    assert "application_projection_commit" not in original_stage["source_manifest"]
                                    query.execute(f"SELECT * FROM {settings.database.postgres_snapshot_table} WHERE id=%s",
                                        (original_asset["runtime_result"]["snapshot"]["id"],))
                                    snapshot_row = query.fetchone()
                                    assert snapshot_row is not None
                                    query.execute(f"SELECT * FROM {settings.database.postgres_event_table} WHERE session_id=%s ORDER BY event_sequence",
                                        (session["id"],))
                                    partial_rows = make_json_safe({"snapshot": dict(snapshot_row), "events": [dict(row) for row in query.fetchall()]})
                                    assert len([row for row in partial_rows["events"] if row["type"] == "snapshot.saved"]) == (boundary == "final_transaction")
                                    assert not any(row["type"] == "turn.completed" for row in partial_rows["events"])
                                query.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (task["id"],))
                                origin = query.fetchone()
                                binding = RuntimeBinding.model_validate(task["runtime_binding"])
                                source_identity = original_checkpoint_source(query, settings, binding, origin, original_stage["owner_epoch"])
                                query.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                                    (binding.binding_id,))
                                original_ledger = [row["record"] for row in query.fetchall()]
                            assert len(requests) == 2 and len(original_ledger) == 2
                            assert all(row["phase"] == "completed" for row in original_ledger)
                            await kill_review_at_gate(maintenance, processes, child, observed, blocker_pid)
                        (tmp_path / "asset-gap-before-recovery.json").write_text(json.dumps({
                            "stage": original_stage, "model_ledger": original_ledger,
                            "source_identity": source_identity.model_dump(mode="json"),
                            "worker_pid": child.pid, "boundary": boundary, "blocked_backend": dict(observed), "partial_rows": partial_rows}, ensure_ascii=False, indent=2), encoding="utf-8")
                        provider = DeepAgentCheckpointProvider(settings)
                        async def forbidden_model_resolution(*args, **kwargs):
                            pytest.fail("Source-only terminal oracle must not resolve a current model")

                        adapter = DeepAgentRuntimeAdapter(model_resolver=forbidden_model_resolution,
                            checkpointer_factory=provider.open)
                        try:
                            async with adapter.open_native_reader(parse_graph_input_asset(original_stage["source_manifest"]["graph_input_asset"]),
                                source=source_identity) as (graph, saver):
                                native = await collect_native_terminal(graph, saver, {"configurable": {"thread_id": binding.thread_id}})
                                oracle = {"messages": serialize_messages(native.values["messages"]), "proof": native.proof.model_dump(mode="json")}
                        finally:
                            await provider.close()
                        (tmp_path / "asset-gap-native.json").write_text(json.dumps({
                            "stage": original_stage, "native": oracle, "model_ledger": original_ledger,
                            "worker_pid": child.pid, "boundary": boundary, "blocked_backend": dict(observed), "partial_rows": partial_rows}, ensure_ascii=False, indent=2), encoding="utf-8")
                        await wait_review_expiry(settings, session["id"])
                        await worker("code-review-recovery-admission")
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (task["id"],))
                            terminal_origin = dict(cur.fetchone())
                            assert terminal_origin["status"] == "recovery_required" and terminal_origin["attempt_no"] == 1
                        await PostgresTaskOutbox(settings).relay_once(queue, limit=10)
                        if boundary == "snapshot_second_loss":
                            async with review_sql_gate(maintenance, settings.database.postgres_event_table,
                                "INSERT", "NEW.type='snapshot.saved'") as second_blocker:
                                lost = processes.start("code-review-recovery-lost", "-m", "src.cli.run_agent_v2_worker", "--once",
                                    "--worker-id", "code-review-recovery-lost", "--release-store", str(release_store),
                                    "--release-reference", str(reference_path))
                                second_observed = await wait_review_gate(settings, lost, second_blocker)
                                with postgres_connect(settings) as conn, conn.cursor() as cur:
                                    cur.execute(f"SELECT record FROM {stage_table} WHERE task_id=%s", (task["id"],))
                                    second_stage = cur.fetchone()["record"]
                                    first_link, = second_stage["recoveries"]
                                    assert first_link["resume_phase"] == "finalizing"
                                    assert second_stage["source_manifest"]["runtime_result_asset"] == original_asset
                                    cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (first_link["task_id"],))
                                    lost_row = dict(cur.fetchone())
                                    assert lost_row["status"] == "running" and lost_row["attempt_no"] == 1
                                    late_owner = RuntimeExecutionOwner(binding=binding, owner_epoch=second_stage["owner_epoch"],
                                        owner_token=lost_row["lease_token"], task_id=lost_row["id"], attempt_id=lost_row["attempt_id"],
                                        worker_id=lost_row["worker_id"])
                                await kill_review_at_gate(maintenance, processes, lost, second_observed, second_blocker)
                            (tmp_path / "second-loss-before-recovery.json").write_text(json.dumps({"stage": second_stage,
                                "task_id": lost_row["id"], "attempt_id": lost_row["attempt_id"],
                                "blocked_backend": dict(second_observed), "worker_pid": lost.pid}, ensure_ascii=False, indent=2), encoding="utf-8")
                            await wait_review_expiry(settings, session["id"])
                            await worker("code-review-recovery-admission-second")
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (lost_row["id"],))
                                terminal_lost = dict(cur.fetchone())
                                assert terminal_lost["status"] == "recovery_required" and terminal_lost["attempt_no"] == 1
                            await PostgresTaskOutbox(settings).relay_once(queue, limit=10)
                        await worker("code-review-recovery-finalizer")
                    else:
                        await worker("code-review-worker")
                    completed = await detail(session["id"])
                    assert completed["status"] == "completed", completed
                    assert len(requests) == 2 and len(observed_file_evidence) == 1
                    snapshots = await client.get(f"/sessions/{session['id']}/snapshots?include_graph_state=true&limit=1")
                    assert snapshots.status_code == 200, (snapshots.status_code, snapshots.text)
                    full_snapshot, = snapshots.json()
                    assert full_snapshot["id"] == completed["last_snapshot"]["id"]
                    snapshot = full_snapshot["graph_state"]
                    assert snapshot["selected_agent_key"] == "code-review-agent"
                    assert snapshot["model_response_summary"]["structured_result"] == GUIDANCE
                    if oracle is not None:
                        assert snapshot["framework_messages"] == oracle["messages"]
                        assert snapshot["model_response_summary"]["native_terminal"] == oracle["proof"]
                    tools = {row["data"]["tool_call_id"]: row["data"] for row in snapshot["framework_messages"] if row["type"] == "tool"}
                    assert tools["read-addition"]["status"] == "success" and "return left - right" in tools["read-addition"]["content"]
                    assert tools["read-denied"]["status"] == "error" and PRIVATE not in json.dumps(completed)
                    assert not completed["pending_approvals"]
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        if terminal_lost is not None:
                            cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (terminal_lost["id"],))
                            assert dict(cur.fetchone()) == terminal_lost
                        if terminal_origin is not None:
                            cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (task["id"],))
                            assert dict(cur.fetchone()) == terminal_origin
                        cur.execute(f"SELECT status,attempt_no FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (task["id"],))
                        saved_task = dict(cur.fetchone())
                        cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                            (task["runtime_binding"]["binding_id"],))
                        ledger = [row["record"] for row in cur.fetchall()]
                        cur.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} WHERE stream=%s AND payload->>'task_id'=%s ORDER BY id LIMIT 1",
                            (queue.stream, task["id"]))
                        delivery = cur.fetchone()["payload"]
                    assert saved_task == {"status": "recovery_required" if boundary != "complete" else "completed", "attempt_no": 1}
                    if boundary != "complete":
                        assert ledger == original_ledger
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE task_id=%s", (task["id"],))
                            projected = cur.fetchone()["record"]
                            assert projected["phase"] == "projected" and len(projected["recoveries"]) == (2 if terminal_lost is not None else 1)
                            link = projected["recoveries"][-1]
                            if terminal_lost is not None:
                                first, second = projected["recoveries"]
                                assert first["task_id"] == second["predecessor_task_id"] == terminal_lost["id"]
                                assert first["predecessor_task_id"] == task["id"]
                                assert second["predecessor_attempt_id"] == terminal_lost["attempt_id"]
                            assert link["resume_phase"] == ("settling" if boundary == "projected" else "finalizing")
                            if original_asset is not None:
                                assert projected["source_manifest"]["runtime_result_asset"] == original_asset
                            if partial_rows is not None:
                                assert projected["source_manifest"]["snapshot_projection_commit"] == original_stage["source_manifest"]["snapshot_projection_commit"]
                                cur.execute(f"SELECT * FROM {settings.database.postgres_snapshot_table} WHERE id=%s", (partial_rows["snapshot"]["id"],))
                                assert make_json_safe(dict(cur.fetchone())) == partial_rows["snapshot"]
                                for row in partial_rows["events"]:
                                    cur.execute(f"SELECT * FROM {settings.database.postgres_event_table} WHERE id=%s", (row["id"],))
                                    assert make_json_safe(dict(cur.fetchone())) == row
                            cur.execute(f"SELECT status,operation,parent_task_id,attempt_no FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (link["task_id"],))
                            assert dict(cur.fetchone()) == {"status": "completed", "operation": "message_recover", "parent_task_id": terminal_lost["id"] if terminal_lost is not None else task["id"], "attempt_no": 1}
                    if late_owner is not None:
                        stages = FrameworkMessageStages(PostgresAgentTaskStore(settings, PostgresSessionStore(settings)))
                        with pytest.raises(ContinuationLeaseLostError):
                            await stages.resume_finalizing(late_owner)
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE task_id=%s", (task["id"],))
                            assert cur.fetchone()["record"] == projected
                    assert len(ledger) == 2 and all(row["phase"] == "completed" for row in ledger)
                    verified_objects = {}
                    for row in ledger:
                        call = FrameworkModelCallRecord.model_validate(row)
                        assert call.request and call.settled_response_id
                        wire, = call.wire_observations
                        assert wire.response_complete and wire.response_status_code == 200
                        assert not wire.request_body_truncated and not wire.response_body_truncated
                        for ref in (call.request, *[item.response for item in call.response_observations], wire.request, wire.response):
                            assert ref is not None
                            owned_objects.append(ref.storage_uri)
                            raw = (await objects.read_object_uri(ref.storage_uri))["content"]
                            assert len(raw) == ref.size_bytes and hashlib.sha256(raw).hexdigest() == ref.sha256
                            verified_objects[ref.storage_uri] = ref.model_dump(mode="json")
                    events_response = await client.get(f"/sessions/{session['id']}/events/history?limit=500")
                    assert events_response.status_code == 200
                    events_before = events_response.json()
                    assert len([row for row in events_before if row["type"] == "turn.completed"]) == 1
                    await queue.enqueue(delivery)
                    await worker("code-review-terminal-replay")
                    assert await detail(session["id"]) == completed and len(requests) == 2
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        if terminal_lost is not None:
                            cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (terminal_lost["id"],))
                            assert dict(cur.fetchone()) == terminal_lost
                        if terminal_origin is not None:
                            cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (task["id"],))
                            assert dict(cur.fetchone()) == terminal_origin
                        cur.execute(f"SELECT status,attempt_no FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (task["id"],))
                        assert dict(cur.fetchone()) == saved_task
                        cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                            (task["runtime_binding"]["binding_id"],))
                        assert [row["record"] for row in cur.fetchall()] == ledger
                    events_after = await client.get(f"/sessions/{session['id']}/events/history?limit=500")
                    assert events_after.status_code == 200 and events_after.json() == events_before
                    recovery_markers = {}
                    if boundary != "complete":
                        names = ["code-review-recovery-admission", "code-review-recovery-finalizer", "code-review-terminal-replay"]
                        if terminal_lost is not None:
                            names.extend(["code-review-recovery-lost", "code-review-recovery-admission-second"])
                        for name in names:
                            raw = (tmp_path / (name + ".stderr")).read_text(encoding="utf-8")
                            markers = {marker: raw.count(marker) for marker in (
                                "official_chat_model_created", "deep_agent_root_stream_bound",
                                "framework_message_original_result_read", "framework_message_finalization_resuming")}
                            executed = markers["official_chat_model_created"] or markers["deep_agent_root_stream_bound"]
                            assert not executed, "Recovery entered the original model/execution entry; see preserved CLI stderr"
                            recovery_markers[name] = markers
                        assert recovery_markers["code-review-recovery-admission"]["framework_message_original_result_read"] == (boundary == "asset_gap")
                        assert recovery_markers["code-review-recovery-finalizer"]["framework_message_finalization_resuming"] == (boundary != "projected")
                        settled = (tmp_path / "code-review-recovery-finalizer.stderr").read_text(encoding="utf-8")
                        assert "framework_message_projected_settled" in settled
                    assert not await queue.pending()
                    probe = Redis.from_url(stream_observer_url or settings.database.redis_url, decode_responses=True)
                    try:
                        group, = [row for row in await probe.xinfo_groups(queue.stream) if row["name"] == queue.group]
                        stream = await probe.xinfo_stream(queue.stream)
                        assert group["last-delivered-id"] == stream["last-generated-id"]
                        assert await probe.xlen(queue.stream + ":dead_letter") == 0
                    finally:
                        await probe.aclose()
                    assert hashlib.sha256(source.read_bytes()).hexdigest() == source_sha
                    assert private.read_text(encoding="utf-8") == PRIVATE
                    (tmp_path / "code-review-cli-evidence.json").write_text(json.dumps({
                        "scope": "production API/independent CLI, local synthetic HTTP model and fixed local project",
                        "task_id": task["id"], "session_id": session["id"], "project_id": project["id"],
                        "source_sha256": source_sha, "structured_guidance": GUIDANCE, "model_ledger": ledger,
                        "verified_model_objects": list(verified_objects.values()), "terminal_replay_additional_calls": 0, "boundary": boundary, "native_oracle": oracle,
                        "origin_task": saved_task, "recovery_markers": recovery_markers, "events": events_before,
                        "projected_stage": projected if boundary != "complete" else None, "partial_rows": partial_rows,
                        "lost_task_id": terminal_lost["id"] if terminal_lost is not None else None,
                        "late_owner_write_rejected": late_owner is not None,
                        "terminal_lost_sha256": (hashlib.sha256(json.dumps(terminal_lost, sort_keys=True, default=str).encode()).hexdigest()
                            if terminal_lost is not None else None),
                        "terminal_origin_sha256": (hashlib.sha256(json.dumps(terminal_origin, sort_keys=True, default=str).encode()).hexdigest()
                            if terminal_origin is not None else None),
                    }, indent=2), encoding="utf-8")
            finally:
                await queue.close()
