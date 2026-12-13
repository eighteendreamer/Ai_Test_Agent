"""Real provider SSE prefix to durable Session SSE before graph completion."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from threading import Event
from time import monotonic
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis

from src.core.config import FrameworkMessageSubmissionPolicy
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.postgres_runtime_owner import runtime_owner_table
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.schemas.framework_model_call import FrameworkModelCallRecord
from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.settings import ModelConfigUpdateRequest
from tests import test_framework_chat_models as providers
from tests.test_code_review_quality_capture_cli import remove_quality_redis_state
from tests.test_execution_worker_cli import child_environment, configure_live_rustfs, free_port, isolated_runtime, wait_api
from tests.test_framework_release_binding import current_source_release


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires isolated PostgreSQL/MySQL/RustFS/Redis and owned API/Worker processes")
FIRST, LAST = "审查 src/example.py:1：🙂", "VALUE 为 7。"
FOLLOWUP = "FOLLOWUP_CURRENT_INPUT: read the same fixed source in the new Turn."
FOLLOWUP_ANSWER = "后续审查 src/example.py:1：VALUE 仍为 7。"


@asynccontextmanager
async def owned_stream_runtime(directory):
    """Keep cleanup local to this trial, including a cancelled SDK request."""
    stream = "qa:test:" + uuid4().hex + ":stream:v2"
    bucket = "stream-" + uuid4().hex[:20]
    observation = {}
    async with isolated_runtime(directory) as resources:
        settings, processes, _, objects, _ = resources
        settings.orchestration.agent_task_v2_stream = stream
        configure_live_rustfs(settings)
        settings.storage.rustfs_bucket = bucket
        storage = objects._rustfs_client()
        with pytest.raises(storage.exceptions.ClientError) as missing:
            storage.head_bucket(Bucket=bucket)
        assert missing.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404
        storage.create_bucket(Bucket=bucket)
        try:
            # This fixture owns the complete random bucket, including partial writes.
            yield (*resources[:4], [])
        finally:
            await processes.close()
            keys = [entry["Key"] for page in storage.get_paginator("list_objects_v2").paginate(Bucket=bucket)
                for entry in page.get("Contents", [])]
            for key in keys:
                await objects.delete_object_uri(f"rustfs://{bucket}/{key}")
            assert storage.list_objects_v2(Bucket=bucket)["KeyCount"] == 0
            storage.delete_bucket(Bucket=bucket)
            facts = await capture_database_backup_inventory(settings)
            async with Redis.from_url(settings.database.redis_url) as redis:
                removed = await remove_quality_redis_state(redis, settings, stream, facts.session_ids)
            observation.update(removed_keys=len(removed), removed_objects=len(keys),
                sessions=len(facts.session_ids), bindings=len(facts.runtime_bindings))
            (directory / "stream-cleanup.json").write_text(json.dumps(observation, indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["complete", "interrupt", "queued_followup", "interrupting_followup"])
async def test_code_review_provider_prefix_is_persisted_and_replayed_before_completion(
    tmp_path, current_source_release, monkeypatch, control,
    *, runtime_factory=owned_stream_runtime, object_bucket=None, worker_stream=None, stream_observer_url=None,
    mode_key="code_review",
):
    source = tmp_path / "project" / "src" / "example.py"
    source.parent.mkdir(parents=True)
    source.write_text("VALUE = 7\n", encoding="utf-8")
    source_hash = hashlib.sha256(source.read_bytes()).hexdigest()
    assert mode_key in {"code_review", "default"}
    review = mode_key == "code_review"
    agent = "code-review-agent" if review else "coordinator"
    context = ({"project_source": {"source_type": "local", "root_path": str(source.parents[1])}}
        if review else {"requested_tool_keys": ["session-history"]})
    initial = "Read the fixed source and explain it." if review else "Count only this current session using session-history."
    followup = FOLLOWUP if review else "FOLLOWUP_CURRENT_INPUT: count only this session again using session-history."
    first, last, answer = ((FIRST, LAST, FOLLOWUP_ANSWER) if review else
        ("已读取当前会话🙂", "，共一个会话。", "再次读取后仍为一个会话。"))
    tool_name = "read_file" if review else "session-history"
    arguments = {"file_path": "/src/example.py"} if review else {"action": "count_sessions", "scope": "current_session"}
    expected_tool_text = "VALUE = 7" if review else "Counted the current session."
    sent, release, disconnected = Event(), Event(), Event()
    timing = {}
    original = providers._reply

    def reply(transport):
        if not review:
            offered = {item["function"]["name"] for item in requests[-1]["body"]["tools"]}
            assert tool_name in offered and "read_file" not in offered
        response = original(transport)
        response["id"] = f"chatcmpl_stream_{len(requests)}"
        if len(requests) in {1, 3}:
            response["choices"][0].update(finish_reason="tool_calls", message={"role": "assistant", "content": "",
                "tool_calls": [{"id": "read-source" if len(requests) == 1 else "read-followup-source", "type": "function", "function": {
                    "name": tool_name, "arguments": json.dumps(arguments)}}]})
        else:
            assert len(requests) in {2, 4}
            tool_rows = [row for row in requests[-1]["body"]["messages"] if row["role"] == "tool"]
            if len(requests) == 2:
                assert len(tool_rows) == 1
            tool, = [row for row in tool_rows if row["tool_call_id"] == ("read-source" if len(requests) == 2 else "read-followup-source")]
            assert expected_tool_text in tool["content"]
            response["choices"][0]["message"]["content"] = first + last if len(requests) == 2 else answer
        if len(requests) >= 3:
            messages = requests[-1]["body"]["messages"]
            assert len([row for row in messages if row["role"] == "user" and row["content"] == followup]) == 1
            if control == "queued_followup":
                assert sum(row["role"] == "assistant" and row.get("content") == first + last for row in messages) == 1
            if control == "interrupting_followup":
                assert not any(row["role"] == "assistant" and row.get("content") == first + last for row in messages)
        return response

    def frames(events):
        if len(requests) != 2:
            return events
        event, = events
        return [{**event, "usage": None, "choices": [{"index": 0, "finish_reason": None,
            "delta": {"role": "assistant", "content": first}}]},
            {**event, "choices": [{"index": 0, "finish_reason": "stop", "delta": {"content": last}}]}]

    def write_body(handler, raw):
        if len(requests) != 2:
            handler.wfile.write(raw)
            return
        prefix, rest = raw.split(b"\n\n", 1)
        handler.wfile.write(prefix + b"\n\n")
        handler.wfile.flush()
        timing["provider_prefix"] = monotonic()
        sent.set()
        if control in {"interrupt", "interrupting_followup"}:
            # Only the actual SDK closing this in-flight response produces EOF.
            # The provider never releases the suffix in this scenario.
            handler.connection.settimeout(45)
            assert handler.connection.recv(1) == b"", "Unexpected extra provider request bytes"
            timing["provider_disconnect"] = monotonic()
            disconnected.set()
        else:
            assert release.wait(60), "Test did not release the controlled provider response"
            handler.wfile.write(rest)

    monkeypatch.setattr(providers, "_reply", reply)
    with providers._provider("openai_chat_completions", stream_events=frames, write_body=write_body) as (url, requests):
        try:
            async with runtime_factory(tmp_path) as (settings, processes, _run_queue, objects, owned_objects):
                release_store, reference = current_source_release
                reference_path = tmp_path / "stream-release.json"
                reference_path.write_text(reference.model_dump_json(), encoding="utf-8")
                settings.deep_agents.enabled = True
                settings.deep_agents.checkpoint_enabled = True
                settings.deep_agents.read_only_filesystem_enabled = review
                settings.deep_agents.governed_tools_enabled = True
                settings.deep_agents.pilot_mode_keys = [mode_key]
                settings.deep_agents.release_store = release_store
                settings.deep_agents.release_reference = reference_path
                settings.deep_agents.message_submission_policy = FrameworkMessageSubmissionPolicy(
                    checkpoint_namespace="review-stream:v2", max_calls=4, max_tokens=1_000_000, deadline_seconds=300)
                if worker_stream is not None:
                    settings.orchestration.agent_task_v2_stream = worker_stream
                settings.orchestration.agent_task_v2_consumer_group = "review-stream-" + uuid4().hex[:16]
                settings.orchestration.session_sse_poll_seconds = .05
                configure_live_rustfs(settings)
                if object_bucket is not None:
                    settings.storage.rustfs_bucket = object_bucket
                models = MySQLModelConfigStore(settings)
                models.initialize()
                model = models.upsert(ModelConfigUpdateRequest(model_name="review-stream-local", provider="openai",
                    transport="openai_chat_completions", base_url=url, api_key=uuid4().hex, is_active=True,
                    use_provider_defaults=False, capability_overrides=ModelCapabilitiesOverride(streaming=True), max_output_tokens=2048))
                processes.env = child_environment(settings)
                port = free_port()
                api = processes.start("review-stream-api", "-m", "uvicorn", "src.main:app", "--host", "127.0.0.1", "--port", str(port))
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

                        async def execute_followup(future, original_task, original_ledger):
                            """Consume the admitted future Turn through the original queue/CLI."""
                            assert future["runtime_binding"]["binding_id"] != original_task["runtime_binding"]["binding_id"]
                            assert future["turn_id"] != original_task["turn_id"]
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (original_task["id"],))
                                original_row = dict(cur.fetchone())
                                cur.execute(f"SELECT status,attempt_no FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (future["id"],))
                                assert dict(cur.fetchone()) == {"status": "queued", "attempt_no": 0}
                            assert await PostgresTaskOutbox(settings).relay_once(queue, limit=10) == 1
                            runner = processes.start("review-followup-worker", "-m", "src.cli.run_agent_v2_worker", "--once",
                                "--worker-id", "review-followup-worker", "--release-store", str(release_store),
                                "--release-reference", str(reference_path))
                            assert await processes.wait(runner, timeout=300) == 0
                            finished = await get("/sessions/" + session["id"])
                            assert finished["status"] == "completed" and finished["metadata"]["control"]["last_turn_id"] == future["turn_id"]
                            users = [row for row in finished["messages"] if row["role"] == "user" and row["content"] == followup]
                            assert len(users) == 1 and users[0]["metadata"]["turn_id"] == future["turn_id"]
                            answers = [row for row in finished["messages"] if row["role"] == "assistant" and row["content"] == answer]
                            assert len(answers) == 1 and answers[0]["metadata"]["turn_id"] == future["turn_id"]
                            snapshots = await get(f"/sessions/{session['id']}/snapshots?include_graph_state=true&limit=1")
                            snapshot, = snapshots
                            assert snapshot["graph_state"]["turn_id"] == future["turn_id"]
                            native_users = [row for row in snapshot["graph_state"]["framework_messages"] if row["type"] == "human" and row["data"]["content"] == followup]
                            assert len(native_users) == 1
                            events = await get(f"/sessions/{session['id']}/events/history?limit=500")
                            completed = [row for row in events if row["type"] == "turn.completed" and row["turn_id"] == future["turn_id"]]
                            assert len(completed) == 1
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute(f"SELECT status,attempt_no FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (future["id"],))
                                assert dict(cur.fetchone()) == {"status": "completed", "attempt_no": 1}
                                cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (future["id"],))
                                future_row = dict(cur.fetchone())
                                cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                                    (future["runtime_binding"]["binding_id"],))
                                future_ledger = [row["record"] for row in cur.fetchall()]
                                cur.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} WHERE stream=%s AND payload->>'task_id' IN (%s,%s) ORDER BY id",
                                    (queue.stream, original_task["id"], future["id"]))
                                deliveries = [row["payload"] for row in cur.fetchall()]
                            assert len(requests) == 4 and len(future_ledger) == 2
                            assert snapshot["graph_state"]["mode_key"] == mode_key
                            assert snapshot["graph_state"]["selected_agent_key"] == agent
                            assert all(row["phase"] == "completed" for row in future_ledger)
                            assert len(deliveries) == 2
                            verified = {}
                            for row in future_ledger:
                                call = FrameworkModelCallRecord.model_validate(row)
                                wire, = call.wire_observations
                                assert wire.response_complete and wire.response_status_code == 200
                                for ref in (call.request, *[item.response for item in call.response_observations], wire.request, wire.response):
                                    assert ref is not None
                                    owned_objects.append(ref.storage_uri)
                                    raw = (await objects.read_object_uri(ref.storage_uri))["content"]
                                    assert len(raw) == ref.size_bytes and hashlib.sha256(raw).hexdigest() == ref.sha256
                                    verified[ref.storage_uri] = ref.model_dump(mode="json")
                            assert len(verified) == 8
                            for index, delivery in enumerate(deliveries):
                                await queue.enqueue(delivery)
                                name = "review-followup-replay-" + str(index)
                                replay = processes.start(name, "-m", "src.cli.run_agent_v2_worker", "--once", "--worker-id", name,
                                    "--release-store", str(release_store), "--release-reference", str(reference_path))
                                assert await processes.wait(replay, timeout=180) == 0
                            assert await get("/sessions/" + session["id"]) == finished
                            assert await get(f"/sessions/{session['id']}/events/history?limit=500") == events
                            assert len(requests) == 4 and not await queue.pending()
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (original_task["id"],))
                                assert dict(cur.fetchone()) == original_row
                                cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                                    (original_task["runtime_binding"]["binding_id"],))
                                assert [row["record"] for row in cur.fetchall()] == original_ledger
                                cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                                    (future["runtime_binding"]["binding_id"],))
                                assert [row["record"] for row in cur.fetchall()] == future_ledger
                                cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (future["id"],))
                                assert dict(cur.fetchone()) == future_row
                            probe = Redis.from_url(stream_observer_url or settings.database.redis_url, decode_responses=True)
                            try:
                                group, = [row for row in await probe.xinfo_groups(queue.stream) if row["name"] == queue.group]
                                stream = await probe.xinfo_stream(queue.stream)
                                redis_state = {"dead_letter": await probe.xlen(queue.stream + ":dead_letter"),
                                    "last_delivered_id": group["last-delivered-id"], "last_generated_id": stream["last-generated-id"]}
                                assert redis_state["dead_letter"] == 0 and redis_state["last_delivered_id"] == redis_state["last_generated_id"]
                            finally:
                                await probe.aclose()
                            assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
                            (tmp_path / "review-followup-evidence.json").write_text(json.dumps({"control": control,
                                "scope": "production concurrent admission and independent CLI; local synthetic provider and fixed project",
                                "mode_key": mode_key, "agent": agent, "tool_name": tool_name,
                                "original_turn": original_task["turn_id"], "future_turn": future["turn_id"],
                                "original_task_id": original_task["id"], "future_task_id": future["id"],
                                "original_binding": original_task["runtime_binding"]["binding_id"], "future_binding": future["runtime_binding"]["binding_id"],
                                "original_phases": [row["phase"] for row in original_ledger], "future_ledger": future_ledger,
                                "original_row_sha256": hashlib.sha256(json.dumps(original_row, sort_keys=True, default=str).encode()).hexdigest(),
                                "future_row_sha256": hashlib.sha256(json.dumps(future_row, sort_keys=True, default=str).encode()).hexdigest(),
                                "redis_state": redis_state,
                                "current_input_count": len(native_users), "model_calls": len(requests), "verified_objects": list(verified.values()),
                                "admission_seconds": timing["followup_admitted"] - timing["followup_started"],
                                "events": events, "source_sha256": source_hash}, ensure_ascii=False, indent=2), encoding="utf-8")

                        project = await post("/projects", {"project_key": "stream-" + uuid4().hex, "name": "Stream fixture"}, 201)
                        session = await post("/sessions", {"mode_key": mode_key, "project_id": project["id"]}, 200)
                        accepted = await post(f"/sessions/{session['id']}/messages", {
                            "content": initial, "mode_key": mode_key,
                            "agent_key": agent, "model_key": model.key, "context": context,
                            "metadata": {"client_message_id": "stream-review"}}, 202)
                        task = accepted["task"]
                        assert session["mode_key"] == mode_key and task["runtime_binding"]["runtime_kind"] == "deepagents"
                        await PostgresTaskOutbox(settings).relay_once(queue, limit=10)
                        child = processes.start("review-stream-worker", "-m", "src.cli.run_agent_v2_worker", "--once",
                            "--worker-id", "review-stream-worker", "--release-store", str(release_store),
                            "--release-reference", str(reference_path))
                        first_delta = None
                        future = None
                        try:
                            async with asyncio.timeout(60):
                                async with client.stream("GET", f"/sessions/{session['id']}/events") as response:
                                    assert response.status_code == 200 and response.headers["content-type"].startswith("text/event-stream")
                                    async for line in response.aiter_lines():
                                        if line.startswith("data:"):
                                            event = json.loads(line[5:].strip())
                                            if event["type"] == "assistant.stream.delta":
                                                first_delta = event
                                                break
                            timing["client_prefix"] = monotonic()
                            assert first_delta is not None and first_delta["payload"]["delta"] == first
                            assert sent.is_set() and not release.is_set() and child.poll() is None
                            persisted = await get(f"/sessions/{session['id']}/events/history?limit=500")
                            assert first_delta == next(row for row in persisted if row["id"] == first_delta["id"])
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                                    (task["runtime_binding"]["binding_id"],))
                                inflight_ledger = [row["record"] for row in cur.fetchall()]
                                phases = [row["phase"] for row in inflight_ledger]
                            assert sorted(phases) == ["completed", "invoking"]
                            if control in {"queued_followup", "interrupting_followup"}:
                                timing["followup_started"] = monotonic()
                                async with asyncio.timeout(30):
                                    receipt = await post(f"/sessions/{session['id']}/messages", {
                                        "content": followup, "mode_key": mode_key, "agent_key": agent, "model_key": model.key,
                                        "submit_mode": "queued", "interrupt_if_busy": control == "interrupting_followup",
                                        "context": context,
                                        "metadata": {"client_message_id": "review-followup"}}, 202)
                                timing["followup_admitted"] = monotonic()
                                future = receipt["task"]
                                assert sent.is_set() and not release.is_set()
                                assert future["status"] == "queued" and future["attempt_no"] == 0
                                if control == "queued_followup":
                                    assert child.poll() is None
                                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                                        cur.execute(f"SELECT status,interrupt_requested FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (task["id"],))
                                        assert dict(cur.fetchone()) == {"status": "running", "interrupt_requested": False}
                                        cur.execute(f"SELECT record->>'phase' AS phase FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s", (task["runtime_binding"]["binding_id"],))
                                        assert sorted(row["phase"] for row in cur.fetchall()) == ["completed", "invoking"]
                            if control in {"interrupt", "interrupting_followup"}:
                                stopped = (await post(f"/sessions/{session['id']}/interrupt",
                                    {"source": "formal-stream-test", "reason": "Stop the in-flight review"}, 200)
                                    if future is None else await get("/sessions/" + session["id"]))
                                assert stopped["status"] == stopped["control_state"] == "interrupted"
                                assert stopped["is_interrupted"] and not stopped["is_resumable"]
                                assert await asyncio.to_thread(disconnected.wait, 30), "Cancelled CLI kept the provider connection open"
                                assert not release.is_set()
                                assert await processes.wait(child, timeout=60) == 0
                                detail = await get("/sessions/" + session["id"])
                                events = await get(f"/sessions/{session['id']}/events/history?limit=500")
                                assert detail["status"] == "interrupted" and not detail["is_resumable"]
                                assert [row for row in events if row["type"] == "assistant.stream.delta"] == [first_delta]
                                assert not any(row["type"] == "turn.completed" for row in events)
                                assert not any(row["role"] == "assistant" and last in row["content"] for row in detail["messages"])
                                with postgres_connect(settings) as conn, conn.cursor() as cur:
                                    cur.execute(f"SELECT status,attempt_no,interrupt_requested FROM {settings.database.postgres_agent_task_table} WHERE id=%s",
                                        (task["id"],))
                                    saved_task = dict(cur.fetchone())
                                    cur.execute(f"SELECT execution_state,expires_at<=clock_timestamp() AS expired FROM {runtime_owner_table(settings)} WHERE binding_id=%s",
                                        (task["runtime_binding"]["binding_id"],))
                                    assert dict(cur.fetchone()) == {"execution_state": "interrupted", "expired": True}
                                    cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                                        (task["runtime_binding"]["binding_id"],))
                                    ledger = [row["record"] for row in cur.fetchall()]
                                    cur.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} WHERE stream=%s AND payload->>'task_id'=%s ORDER BY id LIMIT 1",
                                        (queue.stream, task["id"]))
                                    delivery = cur.fetchone()["payload"]
                                assert saved_task == {"status": "interrupted", "attempt_no": 1, "interrupt_requested": True}
                                assert [row["phase"] for row in ledger] == ["completed", "unknown"]
                                assert ledger[0] == inflight_ledger[0], "Interrupt changed the completed physical call"
                                interrupted_call = FrameworkModelCallRecord.model_validate(ledger[1])
                                assert interrupted_call.outcome_code == "execution_interrupted"
                                assert interrupted_call.settled_at is not None
                                assert interrupted_call.usage is None and interrupted_call.settled_response_id is None
                                assert interrupted_call.response_observations == []
                                settlement_fields = {"phase", "outcome_code", "settled_at"}
                                assert {key: value for key, value in ledger[1].items() if key not in settlement_fields} == {
                                    key: value for key, value in inflight_ledger[1].items() if key not in settlement_fields}
                                budget = await PostgresFrameworkModelCalls(settings).snapshot(
                                    RuntimeBinding.model_validate(task["runtime_binding"]))
                                assert budget.reserved_calls == 2 and budget.unknown_calls == 1
                                assert budget.charged_tokens == budget.actual_tokens + interrupted_call.intent.reserved_tokens
                                verified = {}
                                for row in ledger:
                                    call = FrameworkModelCallRecord.model_validate(row)
                                    references = [call.request, *[item.response for item in call.response_observations]]
                                    for wire in call.wire_observations:
                                        references.extend([wire.request, wire.response])
                                    for ref in references:
                                        assert ref is not None
                                        raw = (await objects.read_object_uri(ref.storage_uri))["content"]
                                        assert len(raw) == ref.size_bytes and hashlib.sha256(raw).hexdigest() == ref.sha256
                                        verified[ref.storage_uri] = ref.model_dump(mode="json")
                                assert len(verified) == 5  # First complete call's four objects, then the pending request.
                                assert len(requests) == 2
                                await queue.enqueue(delivery)
                                replay = processes.start("review-interrupt-replay", "-m", "src.cli.run_agent_v2_worker", "--once",
                                    "--worker-id", "review-interrupt-replay", "--release-store", str(release_store),
                                    "--release-reference", str(reference_path))
                                assert await processes.wait(replay, timeout=180) == 0
                                assert await get("/sessions/" + session["id"]) == detail
                                assert await get(f"/sessions/{session['id']}/events/history?limit=500") == events
                                assert len(requests) == 2 and not await queue.pending()
                                with postgres_connect(settings) as conn, conn.cursor() as cur:
                                    cur.execute(f"SELECT status,attempt_no,interrupt_requested FROM {settings.database.postgres_agent_task_table} WHERE id=%s",
                                        (task["id"],))
                                    assert dict(cur.fetchone()) == saved_task
                                    cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                                        (task["runtime_binding"]["binding_id"],))
                                    assert [row["record"] for row in cur.fetchall()] == ledger
                                assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash
                                (tmp_path / "review-interrupt-evidence.json").write_text(json.dumps({
                                    "scope": "production API/independent CLI; real storage; local synthetic provider socket EOF",
                                    "control": control, "task_id": task["id"], "session_id": session["id"], "task": saved_task,
                                    "model_phases": [row["phase"] for row in ledger], "model_calls": len(requests),
                                    "model_ledger": ledger, "verified_objects": list(verified.values()),
                                    "provider_connection_closed": disconnected.is_set(), "provider_suffix_released": release.is_set(),
                                    "terminal_replay_additional_calls": 0, "first_delta": first_delta,
                                    "source_sha256": source_hash}, ensure_ascii=False, indent=2), encoding="utf-8")
                                if future is not None:
                                    await execute_followup(future, task, ledger)
                                return
                        finally:
                            release.set()
                        assert await processes.wait(child, timeout=300) == 0
                        completed = await get("/sessions/" + session["id"])
                        assert completed["status"] == "completed", completed
                        assistant, = [row for row in completed["messages"] if row["role"] == "assistant"]
                        assert assistant["content"] == first + last
                        events = await get(f"/sessions/{session['id']}/events/history?limit=500")
                        deltas = [row for row in events if row["type"] == "assistant.stream.delta"]
                        assert "".join(row["payload"]["delta"] for row in deltas) == first + last
                        assert len([row for row in events if row["type"] == "assistant.stream.started"]) == 1
                        assert {(row["payload"]["turn_id"], row["payload"]["message_id"]) for row in deltas} == {
                            (task["turn_id"], assistant["id"])}
                        replayed = []
                        async with asyncio.timeout(30):
                            async with client.stream("GET", f"/sessions/{session['id']}/events",
                                headers={"Last-Event-ID": first_delta["id"]}) as response:
                                async for line in response.aiter_lines():
                                    if line.startswith("data:"):
                                        event = json.loads(line[5:].strip())
                                        replayed.append(event)
                                        if event["type"] == "turn.completed":
                                            break
                        assert [row["id"] for row in replayed if row["type"] == "assistant.stream.delta"] == [row["id"] for row in deltas[1:]]
                        assert first_delta["id"] not in {row["id"] for row in replayed}
                        assert len(requests) == 2 and all(row["body"].get("stream") is True for row in requests)
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'",
                                (task["runtime_binding"]["binding_id"],))
                            ledger = [row["record"] for row in cur.fetchall()]
                        assert len(ledger) == 2 and all(row["phase"] == "completed" for row in ledger)
                        verified = {}
                        for row in ledger:
                            call = FrameworkModelCallRecord.model_validate(row)
                            wire, = call.wire_observations
                            assert wire.response_complete and wire.response_status_code == 200
                            for ref in (call.request, *[item.response for item in call.response_observations], wire.request, wire.response):
                                assert ref is not None
                                owned_objects.append(ref.storage_uri)
                                raw = (await objects.read_object_uri(ref.storage_uri))["content"]
                                assert len(raw) == ref.size_bytes and hashlib.sha256(raw).hexdigest() == ref.sha256
                                verified[ref.storage_uri] = ref.model_dump(mode="json")
                        assert hashlib.sha256(source.read_bytes()).hexdigest() == source_hash and not await queue.pending()
                        (tmp_path / "review-stream-evidence.json").write_text(json.dumps({"control": control, "task_id": task["id"],
                            "session_id": session["id"], "first_delta": first_delta, "deltas": deltas,
                            "model_phases_at_first_delta": phases, "model_calls": 2, "verified_objects": list(verified.values()),
                            "provider_prefix_to_client_seconds": timing["client_prefix"] - timing["provider_prefix"],
                            "scope": "local synthetic provider SSE, real API/CLI/PG/RustFS; one observation, no performance baseline"},
                            ensure_ascii=False, indent=2), encoding="utf-8")
                        if future is not None:
                            await execute_followup(future, task, ledger)
                finally:
                    await queue.close()
        finally:
            release.set()
