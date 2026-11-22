"""H03 through real main/CLIs: admit A while B's owned HTTP is in flight."""
import asyncio
from contextlib import AsyncExitStack, contextmanager
from copy import deepcopy
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from threading import Event, Thread
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
from langchain_core.messages import messages_to_dict
from langgraph.checkpoint.base import empty_checkpoint
import pytest
from redis.asyncio import Redis

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.application.deep_agents.native_terminal import collect_native_terminal
from src.application.runtime.controlled_case_adapter import ControlledCaseGraphAdapter
from src.core.config import FrameworkMessageSubmissionPolicy
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.infrastructure.storage_utils import make_json_safe
from src.runtime.framework_event_completion import original_checkpoint_source
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.postgres_session_store import PostgresSessionStore
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.controlled_case_graph_input import parse_controlled_graph_input
from src.schemas.framework_model_call import FrameworkModelCallRecord
from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.runtime_binding import ControlledCaseExecutionLease, RuntimeBinding, RuntimeExecutionOwner
from src.schemas.settings import ModelConfigUpdateRequest
from tests.test_case_planning import finish, item
from tests.test_execution_worker_cli import child_environment, free_port, wait_api
from tests.test_framework_chat_models import _provider, _reply
from tests.test_framework_release_binding import current_source_release
from tests.redis_ack_fault_relay import redis_ack_gate
from tests.test_smoke_execution_worker_cli import _smoke_runtime


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(any(os.getenv(key) != "1" for key in (
    "RUN_LIVE_EXECUTION_CLI_TESTS", "RUN_LIVE_RUSTFS_TESTS")),
    reason="requires owned main/CLIs, isolated stores, restricted RustFS and loopback HTTP")]
SIBLING_TRANSPORTS = ("openai_chat_completions", "openai_responses", "anthropic_messages",
    "google_gemini_generate_content")


def _sibling_user_text(transport, body):
    if transport == "openai_chat_completions":
        rows = body["messages"]
        contents = [row["content"] for row in rows if row.get("role") == "user"]
        texts = [content if isinstance(content, str) else "".join(
            block.get("text", "") for block in content
            if isinstance(block, dict) and block.get("type") in {"text", "input_text"})
            for content in contents]
    elif transport == "openai_responses":
        texts = [content if isinstance(content, str) else "".join(
            block.get("text", "") for block in content
            if isinstance(block, dict) and block.get("type") in {"text", "input_text"})
            for row in body["input"] if row.get("role") == "user"
            for content in [row.get("content", [])]]
    elif transport == "anthropic_messages":
        texts = [content if isinstance(content, str) else "".join(block.get("text", "")
            for block in content if isinstance(block, dict) and block.get("type") == "text")
            for row in body["messages"] if row.get("role") == "user"
            for content in [row.get("content", [])]]
    elif transport == "google_gemini_generate_content":
        texts = ["".join(part.get("text", "") for part in row.get("parts", [])
            if isinstance(part, dict) and isinstance(part.get("text"), str))
            for row in body["contents"] if row.get("role") == "user"]
    else:
        raise AssertionError(f"unsupported sibling transport: {transport!r}")
    text, = [value for value in texts if value]
    return text


@pytest.mark.parametrize("content", ["review sibling approval", [{
    "type": "input_text", "text": "review sibling approval"}]])
async def test_openai_responses_user_content_accepts_string_and_text_blocks(content):
    assert _sibling_user_text("openai_responses", {"input": [{
        "role": "user", "content": content}]}) == "review sibling approval"


@pytest.mark.parametrize(("transport", "identity", "expected"), [
    ("openai_responses", {"tool_call_id": "A", "arguments": {"task": {"task_id": "A"}}}, "A"),
    ("google_gemini_generate_content", {"tool_call_id": "opaque-id", "arguments": {
        "task": {"task_id": "A"}}}, "A"),
])
async def test_sibling_call_label_uses_native_identity_for_protocol(transport, identity, expected):
    assert _sibling_call_label(transport, identity) == expected


def _sibling_call_label(transport, identity):
    if transport == "google_gemini_generate_content":
        label = identity.get("arguments", {}).get("task", {}).get("task_id")
        assert isinstance(label, str) and label, "Gemini harness labels calls from their native task argument"
        return label
    return identity["tool_call_id"]


def _sibling_native_tool_labels(messages):
    labels_by_call_id = {call["id"]: call["args"]["task"]["task_id"]
        for row in messages if row["type"] == "ai"
        for call in row["data"].get("tool_calls", [])}
    return [labels_by_call_id[row["data"]["tool_call_id"]]
        for row in messages if row["type"] == "tool"]


async def test_sibling_native_tool_labels_follow_native_call_identity():
    messages = [
        {"type": "ai", "data": {"tool_calls": [
            {"id": "opaque-A", "args": {"task": {"task_id": "A"}}},
            {"id": "opaque-B", "args": {"task": {"task_id": "B"}}}]},
        },
        {"type": "tool", "data": {"tool_call_id": "opaque-A"}},
        {"type": "tool", "data": {"tool_call_id": "opaque-B"}},
    ]
    assert _sibling_native_tool_labels(messages) == ["A", "B"]


def _sibling_tool_outputs(transport, body):
    if transport == "openai_chat_completions":
        return [{"tool_call_id": row["tool_call_id"], "content": row["content"]}
            for row in body["messages"] if row.get("role") == "tool"]
    if transport == "openai_responses":
        return [{"tool_call_id": row["call_id"], "content": row["output"]}
            for row in body["input"] if row.get("type") == "function_call_output"]
    if transport == "anthropic_messages":
        calls = {block["id"]: block["input"]["task"]["task_id"]
            for row in body["messages"] if row.get("role") == "assistant"
            for block in row.get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_use"}
        outputs = [{"tool_call_id": calls[block["tool_use_id"]], "content": block["content"]}
            for row in body["messages"] if row.get("role") == "user"
            for block in row.get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_result"]
        if not calls and not outputs:
            return []
        assert set(calls.values()) == {"A", "B"}
        assert len(outputs) == 2
        return outputs
    if transport == "google_gemini_generate_content":
        calls = [part["functionCall"] for row in body["contents"] if row.get("role") == "model"
            for part in row.get("parts", []) if isinstance(part, dict) and "functionCall" in part]
        outputs = [part["functionResponse"] for row in body["contents"] if row.get("role") == "user"
            for part in row.get("parts", []) if isinstance(part, dict) and "functionResponse" in part]
        if not calls and not outputs:
            return []
        labels = [call["args"]["task"]["task_id"] for call in calls]
        assert labels == ["A", "B"]
        assert len(outputs) == 2 and all(row["name"] == "api-test-runner" for row in outputs)
        return [{"tool_call_id": label, "content": json.dumps(output["response"], ensure_ascii=False)}
            for label, output in zip(labels, outputs)]
    raise AssertionError(f"unsupported sibling transport: {transport!r}")


def _sibling_text_reply(transport, reply, response_id, content):
    if transport == "openai_chat_completions":
        reply["id"] = response_id
        reply["choices"][0]["message"]["content"] = content
        return
    if transport == "openai_responses":
        reply.update(id=response_id, status="completed", output=[{
            "id": "msg_" + response_id.removeprefix("resp_"), "type": "message",
            "status": "completed", "role": "assistant", "content": [{
                "type": "output_text", "text": content, "annotations": []}]}])
        return
    if transport == "anthropic_messages":
        reply.update(id=response_id, content=[{"type": "text", "text": content}],
            stop_reason="end_turn", stop_sequence=None)
        return
    if transport == "google_gemini_generate_content":
        reply.update(responseId=response_id, candidates=[{"index": 0,
            "content": {"role": "model", "parts": [{"text": content}]}, "finishReason": "STOP"}])
        return
    raise AssertionError(f"unsupported sibling transport: {transport!r}")


def _sibling_tool_reply(transport, reply, response_id, target):
    calls = [{"name": "api-test-runner", "arguments": json.dumps({
        "worker_action": "execute_task", "_case_action": {"item_key": "target"},
        "task": {"task_id": key, "method": "GET", "path": "/" + key,
            "full_url": target + "/" + key, "timeout_seconds": 60}})}
        for key in ("A", "B")]
    if transport == "anthropic_messages":
        reply.update(id=response_id, stop_reason="tool_use", stop_sequence=None, content=[
            {"type": "text", "text": "Review the two independent reads."},
            *[{"type": "tool_use", "id": key, "name": call["name"], "input": json.loads(call["arguments"])}
                for key, call in zip(("A", "B"), calls)]])
        return
    if transport == "google_gemini_generate_content":
        reply.update(responseId=response_id, candidates=[{"index": 0, "content": {
            "role": "model", "parts": [{"functionCall": {"name": call["name"],
                "args": json.loads(call["arguments"])}} for call in calls]}, "finishReason": "STOP"}])
        return
    if transport == "openai_chat_completions":
        reply["id"] = response_id
        reply["choices"][0].update(finish_reason="tool_calls", message={
            "role": "assistant", "content": "Review the two independent reads.",
            "tool_calls": [{"id": key, "type": "function", "function": call}
                for key, call in zip(("A", "B"), calls)]})
        return
    if transport == "openai_responses":
        reply.update(id=response_id, status="completed", output=[{
            "id": f"fc_{response_id}_{key}", "type": "function_call", "status": "completed",
            "call_id": key, **call} for key, call in zip(("A", "B"), calls)])
        return
    raise AssertionError(f"unsupported sibling transport: {transport!r}")


@contextmanager
def sibling_target():
    entered, release, effects, errors = Event(), Event(), [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            effects.append(self.path)
            if self.path == "/B":
                entered.set()
                if not release.wait(60):
                    errors.append("B response gate timed out")
            raw = json.dumps({"key": self.path[1:]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", entered, release, effects, errors
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        thread.join(5)
        assert not thread.is_alive()


def original_rows(settings):
    tables = [getattr(settings.database, field) for field in (
        "postgres_session_table", "postgres_message_table", "postgres_snapshot_table", "postgres_event_table",
        "postgres_approval_table", "postgres_tool_job_table", "postgres_tool_artifact_table",
        "postgres_test_run_table", "postgres_test_run_item_table", "postgres_test_run_attempt_table",
        "postgres_test_case_result_table", "postgres_agent_task_table", "postgres_agent_attempt_table",
        "postgres_task_outbox_table")]
    tables += [settings.database.postgres_agent_task_table + suffix for suffix in (
        "_runtime", "_interrupt", "_decision", "_model_call", "_model_budget")]
    tables += [settings.deep_agents.checkpoint_schema + "." + table for table in (
        "checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes")]
    with postgres_connect(settings) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        material = {}
        for table in tables:
            cursor.execute(f"SELECT to_jsonb(t) AS row FROM {table} t ORDER BY to_jsonb(t)::text")
            material[table] = [row["row"] for row in cursor.fetchall()]
        return material


@pytest.mark.parametrize("a_decision", ["approved", "denied"])
@pytest.mark.parametrize("transport", SIBLING_TRANSPORTS)
async def test_live_b_accepts_a_without_parallel_graph_or_repeated_effect(
        tmp_path, current_source_release, a_decision, transport, *, boundary="complete"):
    assert boundary in {"complete", "before_b_ack"}
    redis_url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL", "").strip()
    assert redis_url, "an explicit owned test Redis is required"
    planning, graph_requests, provider_errors = [], [], []
    with sibling_target() as (target, entered, release, effects, target_errors):
        def respond(body):
            try:
                response_id = f"resp_h03_{len(sends) + 1}"
                reply = _reply(transport)
                if not planning:
                    context = json.loads(_sibling_user_text(transport, body))
                    content = json.dumps(finish(item(context, "h03-siblings", key="target")))
                    planning.append(deepcopy(body))
                    _sibling_text_reply(transport, reply, response_id, content)
                else:
                    graph_requests.append(deepcopy(body))
                    previous = _sibling_tool_outputs(transport, body)
                    if not previous:
                        _sibling_tool_reply(transport, reply, response_id, target)
                    else:
                        assert [row["tool_call_id"] for row in previous] == ["A", "B"]
                        checks = []
                        for row in previous:
                            if row["tool_call_id"] == "A" and a_decision == "denied":
                                continue
                            result = json.loads(row["content"])
                            checks.append({"name": "Owned read " + row["tool_call_id"],
                                "expected_path_tokens": ["expected_status"], "operator": "equals",
                                "observations": [{"call_id": result["output_reference"]["call_id"],
                                    "output_path_tokens": ["task_result", "response_status"]}]})
                        content = json.dumps({"schema_version": 1,
                            "steps": [{"item_key": "target", "status": "passed" if a_decision == "approved" else "blocked",
                                "summary": "Original paired read evidence.", "checks": checks, "outputs": {}}]})
                        _sibling_text_reply(transport, reply, response_id, content)
                return reply
            except Exception as exc:
                provider_errors.append(type(exc).__name__)
                raise

        with _provider(transport, response_factory=respond) as (model_url, sends):
            async with _smoke_runtime(tmp_path, redis_url, object_patterns=("framework-models/*",)) as (
                    settings, processes, run_queue, objects, _owned):
                release_store, reference = current_source_release
                reference_path = tmp_path / "release.json"
                reference_path.write_text(reference.model_dump_json(), encoding="utf-8")
                settings.orchestration.agent_task_v2_stream = "qa:test:" + uuid4().hex + ":h03"
                settings.orchestration.agent_task_v2_consumer_group = "h03-" + uuid4().hex[:12]
                settings.orchestration.turn_execution_lease_seconds = 20
                settings.orchestration.turn_execution_heartbeat_seconds = 2
                settings.orchestration.resource_default_lease_seconds = 20
                settings.deep_agents.enabled = settings.deep_agents.checkpoint_enabled = True
                settings.deep_agents.governed_tools_enabled = settings.deep_agents.controlled_case_execution_enabled = True
                settings.deep_agents.new_turns_enabled = True
                settings.deep_agents.pilot_mode_keys = ["api_testing"]
                settings.deep_agents.release_store, settings.deep_agents.release_reference = release_store, reference_path
                settings.deep_agents.controlled_case_submission_policy = FrameworkMessageSubmissionPolicy(
                    checkpoint_namespace="h03-siblings:v2", max_calls=8, max_tokens=1_000_000, deadline_seconds=900)
                models = MySQLModelConfigStore(settings)
                models.initialize()
                provider = ("google" if transport.startswith("google") else
                    "anthropic" if transport.startswith("anthropic") else "openai")
                model = models.upsert(ModelConfigUpdateRequest(model_name="h03-loopback", provider=provider,
                    transport=transport, base_url=model_url, api_key=uuid4().hex, is_active=True,
                    use_provider_defaults=False, capability_overrides=ModelCapabilitiesOverride(streaming=False),
                    max_output_tokens=2048))
                processes.env = child_environment(settings)
                port = free_port()
                api = processes.start("h03-api", "-m", "uvicorn", "src.main:app",
                    "--host", "127.0.0.1", "--port", str(port))
                queue = RedisTaskQueue(settings.database.redis_url,
                    stream=settings.orchestration.agent_task_v2_stream,
                    group=settings.orchestration.agent_task_v2_consumer_group, socket_timeout_seconds=1)
                await queue.connect()
                session_events, pids, faults = set(), [os.getpid(), api.pid], AsyncExitStack()
                def start_worker(name, *, formal=True, redis_endpoint=None):
                    previous = processes.env
                    try:
                        if redis_endpoint is not None:
                            proxied = settings.model_copy(deep=True)
                            proxied.database.redis_url = redis_endpoint
                            processes.env = child_environment(proxied)
                        return processes.start(name, "-m",
                            "src.cli.run_agent_v2_worker" if formal else "src.cli.run_redis_worker",
                            "--once", "--worker-id", name, *(("--release-store", str(release_store),
                                "--release-reference", str(reference_path)) if formal else ()))
                    finally:
                        processes.env = previous
                async def worker(name, *, formal=True):
                    child = start_worker(name, formal=formal)
                    assert await processes.wait(child, timeout=240) == 0
                    pids.append(child.pid)
                async def drained(selected):
                    assert not await selected.pending()
                    probe = Redis.from_url(settings.database.redis_url, decode_responses=True)
                    try:
                        group, = [row for row in await probe.xinfo_groups(selected.stream) if row["name"] == selected.group]
                        assert group["last-delivered-id"] == (await probe.xinfo_stream(selected.stream))["last-generated-id"]
                        assert await probe.xlen(selected.stream + ":dead_letter") == 0
                    finally:
                        await probe.aclose()
                try:
                    async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/api/v1", timeout=60) as client:
                        await wait_api(client, api)
                        # API lifespan has initialized the isolated run schema.
                        # H03 tests worker execution, not concurrent schema DDL;
                        # workers use the supported read-only verification path.
                        if "test_runs" not in settings.database.postgres_preinitialized_components:
                            settings.database.postgres_preinitialized_components.append("test_runs")
                        processes.env = child_environment(settings)
                        async def post(path, body, status=200):
                            response = await client.post(path, json=body)
                            assert response.status_code == status, (path, response.status_code, response.text, provider_errors)
                            return response.json()
                        async def get(path):
                            response = await client.get(path)
                            assert response.status_code == 200, (path, response.status_code, response.text)
                            return response.json()
                        project = await post("/projects", {"project_key": "h03-" + uuid4().hex,
                            "name": "Original sibling reads", "base_url": target}, 201)
                        parent = await post("/sessions", {"project_id": project["id"], "mode_key": "api_testing",
                            "preferred_model": model.key})
                        session_events.add("qa:session:" + parent["id"] + ":events")
                        # Same owned-target fixture as the compatibility CLI:
                        # public Session input cannot grant private-host scope.
                        sessions = PostgresSessionStore(settings)
                        trusted = await sessions.get_session(parent["id"])
                        trusted.metadata.update(environment="testing", resource_scope={
                            "project_id": project["id"], "project_url": target})
                        await sessions.save_session(trusted)
                        content = {"objective": "Review independent A and B reads", "expected_status": 200,
                            "steps": [{"method": "GET", "url": target + "/" + key} for key in ("A", "B")]}
                        case = await post(f"/projects/{project['id']}/test-cases", {"case_key": "h03-siblings",
                            "title": content["objective"], "mode_key": "api_testing", "case_type": "json", "content_json": content,
                            "source_refs": [{"source_type": "manual", "source_id": "h03-owned-read-fixture"}],
                            "model_key": "manual", "prompt_version": "manual-v1", "skill_versions": {"manual": "v1"}}, 201)
                        await post(f"/test-cases/{case['case']['id']}/submit-review", {})
                        await post(f"/test-cases/{case['case']['id']}/activate", {})
                        policy = await client.put(f"/projects/{project['id']}/case-plans/policy",
                            json={"action_binding_protocol": "case-action-binding-v1"})
                        assert policy.status_code == 200, policy.text
                        plan = await post(f"/projects/{project['id']}/case-plans", {
                            "objective": content["objective"], "model_key": model.key,
                            "candidate_case_ids": [case["case"]["id"]]}, 201)
                        assert plan["status"] == "planned"
                        launched = await post(f"/projects/{project['id']}/case-plans/{plan['id']}/runs", {
                            "creation_key": "h03-original", "mode_key": "api_testing", "session_id": parent["id"]}, 201)
                        run_id, selected = launched["run"]["id"], launched["items"][0]
                        assert await PostgresTaskOutbox(settings).relay_once(run_queue, limit=1) == 1
                        await worker("h03-run", formal=False)
                        with postgres_connect(settings) as connection, connection.cursor() as cursor:
                            cursor.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE run_item_id=%s",
                                (selected["id"],))
                            initial, = [dict(row) for row in cursor.fetchall()]
                        binding = RuntimeBinding.model_validate(initial["runtime_binding"])
                        (tmp_path / "h03-original-input.json").write_text(json.dumps(
                            initial["input_payload"], ensure_ascii=False, indent=2), encoding="utf-8")
                        assert binding.release_reference == reference and initial["status"] == "queued"
                        assert initial["attempt_no"] == 0 and len(sends) == 1 and effects == []
                        session_events.add("qa:session:" + binding.session_id + ":events")
                        assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
                        await worker("h03-initial")
                        await drained(queue)
                        waiting = await get("/runs/" + run_id)
                        assert waiting["items"][0]["status"] == "waiting_approval" and waiting["results"] == []
                        approvals = await get(f"/sessions/{binding.session_id}/approvals")
                        by_call = {_sibling_call_label(transport, row["metadata"]["framework_native_identity"]): row
                            for row in approvals}
                        assert set(by_call) == {"A", "B"} and len(sends) == 2 and effects == []
                        approval_path = f"/run-items/{selected['id']}/approval"
                        b = await post(approval_path, {"approval_id": by_call["B"]["id"], "decision": "approved"}, 202)
                        assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
                        ack_gate = None
                        if boundary == "before_b_ack":
                            ack_gate = await faults.enter_async_context(redis_ack_gate(
                                settings.database.redis_url, stream=queue.stream, group=queue.group,
                                consumer="h03-B", output=tmp_path / "h03-b-ack-gate.json"))
                        child = start_worker("h03-B", redis_endpoint=ack_gate.url if ack_gate else None)
                        pids.append(child.pid)
                        try:
                            async with asyncio.timeout(60):
                                while not entered.is_set():
                                    assert child.poll() is None, "B Worker exited before the owned request"
                                    await asyncio.sleep(.1)
                            active = original_rows(settings)
                            active_task, = [row for row in active[settings.database.postgres_agent_task_table] if row["id"] == b["task"]["id"]]
                            owner, = active[settings.database.postgres_agent_task_table + "_runtime"]
                            formal_item, = active[settings.database.postgres_test_run_item_table]
                            formal_attempt, = active[settings.database.postgres_test_run_attempt_table]
                            assert active_task["status"] == "running" and owner["execution_state"] == "running"
                            old_owner = RuntimeExecutionOwner(binding=binding, owner_epoch=owner["owner_epoch"],
                                owner_token=owner["owner_token"], task_id=active_task["id"], attempt_id=active_task["attempt_id"],
                                worker_id=active_task["worker_id"], controlled_case_lease=ControlledCaseExecutionLease(
                                    run_id=run_id, run_item_id=selected["id"],
                                    run_item_execution_attempt_id=formal_attempt["id"],
                                    attempt_no=formal_attempt["record"]["attempt_no"], worker_id=active_task["worker_id"],
                                    lease_token=formal_item["record"]["lease_token"],
                                    input_sha256=active_task["input_payload"]["controlled_case_approval_admission"]["input_sha256"]))
                            a = await asyncio.wait_for(post(approval_path, {"approval_id": by_call["A"]["id"],
                                "decision": a_decision, "reason": "Original A decision"}, 202), 10)
                            assert a["task"]["status"] == "queued" and a["task"]["attempt_no"] == 0
                            assert a["task"]["runtime_binding"] == binding.model_dump(mode="json")
                            assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
                            await worker("h03-no-parallel-A")
                            contender_log = (tmp_path / "h03-no-parallel-A.stderr").read_text(encoding="utf-8")
                            assert "agent_task_monitor_deferred" in contender_log
                            assert " ERROR " not in contender_log and "Traceback" not in contender_log
                            assert "agent_task_monitor_wait_failed" not in contender_log
                            queued = original_rows(settings)
                            a_row, = [row for row in queued[settings.database.postgres_agent_task_table] if row["id"] == a["task"]["id"]]
                            assert a_row["status"] == "queued" and a_row["attempt_no"] == 0 and a_row["attempt_id"] is None
                            assert next(row for row in queued[settings.database.postgres_agent_task_table]
                                if row["id"] == b["task"]["id"]) == active_task
                            pending = await queue.pending()
                            probe = Redis.from_url(settings.database.redis_url, decode_responses=True)
                            try:
                                deliveries = await probe.xrange(queue.stream)
                            finally:
                                await probe.aclose()
                            a_message_id, = [message_id for message_id, fields in deliveries
                                if json.loads(fields["payload"])["task_id"] == a["task"]["id"]]
                            a_pending, = [row for row in pending if row["message_id"] == a_message_id]
                            assert a_pending["consumer"] == "h03-no-parallel-A" and a_pending["times_delivered"] == 1
                            for table in (*[settings.deep_agents.checkpoint_schema + "." + name for name in (
                                    "checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes")],
                                    settings.database.postgres_agent_task_table + "_model_call",
                                    settings.database.postgres_agent_task_table + "_model_budget"):
                                assert queued[table] == active[table]
                            assert effects == ["/B"] and len(sends) == 2 and len(graph_requests) == 1
                            inflight_proof = {"b_worker_pid": child.pid, "b_task_id": b["task"]["id"],
                                "a_task_id": a["task"]["id"], "a_message_id": a_message_id,
                                "a_pending": a_pending, "a_attempt_no": a_row["attempt_no"],
                                "owner_task_id": owner["task_id"], "owner_epoch": owner["owner_epoch"],
                                "unchanged_originals": {table: hashlib.sha256(json.dumps(
                                    queued[table], sort_keys=True).encode()).hexdigest() for table in (
                                    *[settings.deep_agents.checkpoint_schema + "." + name for name in (
                                        "checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes")],
                                    settings.database.postgres_agent_task_table + "_model_call",
                                    settings.database.postgres_agent_task_table + "_model_budget")}}
                            (tmp_path / "h03-inflight-proof.json").write_text(json.dumps(
                                inflight_proof, indent=2), encoding="utf-8")
                        finally:
                            release.set()
                        b_loss = None
                        if ack_gate is None:
                            assert await processes.wait(child, timeout=240) == 0
                        else:
                            await asyncio.wait_for(ack_gate.entered.wait(), 60)
                            assert child.poll() is None
                            child.kill()
                            exitcode = await processes.wait(child, timeout=15)
                            assert exitcode != 0
                            parked = original_rows(settings)
                            parked_b, = [row for row in parked[settings.database.postgres_agent_task_table]
                                if row["id"] == b["task"]["id"]]
                            assert parked_b["status"] == "completed" and parked_b["attempt_no"] == 1
                            assert parked_b["result_payload"]["controlled_case_approval_repark"]
                            blocked_ack, = ack_gate.blocked
                            assert blocked_ack["consumer"] == "h03-B"
                            pending_b, = [row for row in await queue.pending()
                                if row["message_id"] == blocked_ack["message_id"]]
                            assert pending_b["consumer"] == "h03-B"
                            assert len(sends) == 2 and effects == ["/B"]
                            await faults.aclose()
                            (tmp_path / "h03-b-before-ack-originals.json").write_text(
                                json.dumps(parked, indent=2), encoding="utf-8")
                            async with asyncio.timeout(10):
                                while next(row for row in await queue.pending()
                                        if row["message_id"] == pending_b["message_id"])["time_since_delivered"] < (
                                        settings.orchestration.redis_task_reclaim_idle_ms):
                                    await asyncio.sleep(.05)
                            await worker("h03-B-original-ack")
                            assert original_rows(settings) == parked
                            remaining_a, = await queue.pending()
                            assert remaining_a["message_id"] == a_message_id
                            assert remaining_a["consumer"] == "h03-no-parallel-A"
                            assert len(sends) == 2 and effects == ["/B"]
                            b_loss = {"pid": child.pid, "exitcode": exitcode, "blocked_ack": blocked_ack,
                                "original_b_task": parked_b, "pending_b_before_reader": pending_b,
                                "pending_a_after_b_ack": remaining_a,
                                "ack_reader_changed_originals": False,
                                "additional_effects": 0, "additional_model_calls": 0,
                                "originals_sha256": hashlib.sha256(
                                    json.dumps(parked, sort_keys=True).encode()).hexdigest()}
                            (tmp_path / "h03-b-ack-loss-proof.json").write_text(
                                json.dumps(b_loss, indent=2), encoding="utf-8")
                        partial = await get("/runs/" + run_id)
                        assert partial["items"][0]["status"] == "waiting_approval" and partial["results"] == []
                        saved_a = next(row for row in await get(f"/sessions/{binding.session_id}/approvals") if row["id"] == by_call["A"]["id"])
                        assert saved_a["status"] == a_decision and saved_a["decision_note"] == "Original A decision"
                        await worker("h03-A")
                        await drained(queue)
                        completed = await get("/runs/" + run_id)
                        result, = completed["results"]
                        assert completed["run"]["status"] == "completed"
                        assert result["status"] == ("passed" if a_decision == "approved" else "blocked")
                        assert result["case_version_id"] == case["version"]["id"] and result["verification_ids"]
                        assert effects == (["/B", "/A"] if a_decision == "approved" else ["/B"])
                        assert len(sends) == 3 and len(graph_requests) == 2 and not provider_errors and not target_errors
                        expected_suffix = {"openai_chat_completions": "/v1/chat/completions",
                            "openai_responses": "/v1/responses", "anthropic_messages": "/v1/messages",
                            "google_gemini_generate_content": "/models/h03-loopback:generateContent"}[transport]
                        assert all(urlsplit(row["path"]).path.endswith(expected_suffix) for row in sends)
                        assert [row["tool_call_id"] for row in _sibling_tool_outputs(
                            transport, graph_requests[-1])] == ["A", "B"]
                        await worker("h03-run-ack", formal=False)
                        await drained(run_queue)
                        terminal = original_rows(settings)
                        tasks = terminal[settings.database.postgres_agent_task_table]
                        assert [row["operation"] for row in sorted(tasks, key=lambda row: row["sequence"])] == [
                            "case_execute", "case_approval", "case_approval"]
                        assert all(row["status"] == "completed" and row["attempt_no"] == 1 for row in tasks)
                        jobs = terminal[settings.database.postgres_tool_job_table]
                        by_native = {_sibling_call_label(transport, row["metadata"]["framework_native_identity"]): row
                            for row in jobs}
                        assert set(by_native) == {"A", "B"}
                        assert by_native["B"]["status"] == "completed"
                        assert by_native["A"]["status"] == ("completed" if a_decision == "approved" else "denied")
                        attempt, = terminal[settings.database.postgres_test_run_attempt_table]
                        asset = attempt["record"]["checkpoint_payload"]["runtime_result_asset"]
                        producer, = [row for row in tasks if row["id"] == asset["task_id"]]
                        with postgres_connect(settings) as connection, connection.cursor() as cursor:
                            source = original_checkpoint_source(cursor, settings, binding, producer, asset["owner_epoch"])
                        provider = DeepAgentCheckpointProvider(settings)
                        def forbidden(*_args, **_kwargs):
                            pytest.fail("A terminal reader attempted model execution")
                        adapter = ControlledCaseGraphAdapter(model_resolver=forbidden,
                            checkpointer_factory=provider.open, model_call_policy=None)
                        graph_input = parse_controlled_graph_input(initial["input_payload"]["case_execution_input"]["graph_input"])
                        try:
                            async with adapter.open_native_reader(graph_input, source=source) as (graph, reader):
                                native = await collect_native_terminal(graph, reader, {"configurable": {"thread_id": binding.thread_id}})
                            messages = messages_to_dict(native.values["messages"])
                            assert [row["type"] for row in messages] == ["human", "ai", "tool", "tool", "ai"]
                            assert messages == asset["runtime_result"]["state"]["framework_messages"]
                            assert messages == asset["runtime_result"]["snapshot"]["graph_state"]["framework_messages"]
                            assert messages[:1] == graph_input.framework_messages
                            assert _sibling_native_tool_labels(messages) == ["A", "B"]
                            config = {"configurable": {"thread_id": binding.thread_id, "checkpoint_ns": "",
                                "checkpoint_id": native.proof.checkpoint_id}}
                            async with provider.open(owner=old_owner) as stale:
                                with pytest.raises(ContinuationLeaseLostError):
                                    await stale.aput(config, empty_checkpoint(), {}, {})
                                with pytest.raises(ContinuationLeaseLostError):
                                    await stale.aput_writes(config, [("messages", "must not persist")], "stale-B")
                        finally:
                            await provider.close()
                        assert original_rows(settings) == terminal
                        verified = {}
                        retained_objects = tmp_path / "verified-model-objects"
                        retained_objects.mkdir()
                        for row in terminal[settings.database.postgres_agent_task_table + "_model_call"]:
                            call = FrameworkModelCallRecord.model_validate(row["record"])
                            assert call.phase == "completed"
                            for reference in [call.request, *[value.response for value in call.response_observations],
                                    *[value for wire in call.wire_observations for value in (wire.request, wire.response)]]:
                                assert reference is not None
                                raw = (await objects.read_object_uri(reference.storage_uri))["content"]
                                assert len(raw) == reference.size_bytes and hashlib.sha256(raw).hexdigest() == reference.sha256
                                (retained_objects / reference.sha256).write_bytes(raw)
                                verified[reference.storage_uri] = hashlib.sha256(raw).hexdigest()
                        assert len(verified) == 8
                        for index, task in enumerate(tasks):
                            wire, = [row["payload"] for row in terminal[settings.database.postgres_task_outbox_table]
                                if row["payload"].get("task_id") == task["id"]]
                            await queue.enqueue(wire)
                            await worker("h03-terminal-" + str(index))
                            await drained(queue)
                            assert original_rows(settings) == terminal and await get("/runs/" + run_id) == completed
                            assert len(sends) == 3 and effects == (["/B", "/A"] if a_decision == "approved" else ["/B"])
                        for uri, digest in verified.items():
                            assert (await objects.read_object_uri(uri))["content"] == (retained_objects / digest).read_bytes()
                        assert len(pids) == len(set(pids))
                        (tmp_path / "h03-sibling-proof.json").write_text(json.dumps(make_json_safe({
                            "scope": "production main/independent CLIs; real stores/SDK/API Runner; synthetic loopback model/target",
                            "a_decision": a_decision, "transport": transport, "pids": pids, "run": completed,
                            "native_messages": messages,
                            "inflight": inflight_proof, "b_ack_loss": b_loss,
                            "originals_sha256": hashlib.sha256(json.dumps(terminal, sort_keys=True).encode()).hexdigest(),
                            "verified_model_objects": verified, "effects": effects, "provider_requests": len(sends),
                            "a_attempt_while_b_running": a_row["attempt_no"],
                            "b_task_unchanged_during_a_admission": True, "stale_b_writes_rejected": 2,
                            "terminal_replay_additional_effects": 0, "terminal_replay_additional_model_calls": 0,
                        }), indent=2), encoding="utf-8")
                finally:
                    release.set()
                    await faults.aclose()
                    await queue.close()
                    probe = Redis.from_url(settings.database.redis_url)
                    try:
                        await probe.delete(settings.orchestration.agent_task_v2_stream,
                            settings.orchestration.agent_task_v2_stream + ":dead_letter",
                            *session_events)
                        assert not session_events or not await probe.exists(*session_events)
                    finally:
                        await probe.aclose()
