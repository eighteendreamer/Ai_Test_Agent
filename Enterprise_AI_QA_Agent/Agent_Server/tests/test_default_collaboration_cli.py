"""Default collaboration through main and separate workers, with a loopback model."""
import json
from datetime import datetime
from uuid import uuid4

import httpx
import pytest

from src.core.config import FrameworkMessageSubmissionPolicy
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.framework_approval_journal import FrameworkApprovalJournal
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.settings import ModelConfigUpdateRequest
from tests import test_framework_chat_models as providers
from tests.test_code_review_stream_cli import (
    owned_stream_runtime, pytestmark,
    test_code_review_provider_prefix_is_persisted_and_replayed_before_completion as run_stream,
)
from tests.test_execution_worker_cli import child_environment, free_port, wait_api
from tests.test_framework_release_binding import current_source_release


@pytest.mark.asyncio
@pytest.mark.parametrize("control", ["queued_followup", "interrupting_followup"])
async def test_default_collaboration_uses_current_history_and_preserves_turn_boundaries(
    tmp_path, current_source_release, monkeypatch, control,
):
    await run_stream(tmp_path, current_source_release, monkeypatch, control, mode_key="default")
    observation = json.loads((tmp_path / "stream-cleanup.json").read_bytes())
    saved = json.loads((tmp_path / "postgres-finally.json").read_bytes())
    assert saved["postgres_approval_table"] == []
    jobs = saved["postgres_tool_job_table"]
    assert len(jobs) == 2 and len({job["call_id"] for job in jobs}) == 2
    assert len({job["session_id"] for job in jobs}) == 1
    for job in jobs:
        assert job["tool_key"] == "session-history" and job["status"] == "completed"
        assert job["input_payload"] == {"action": "count_sessions", "scope": "current_session"}
        assert job["output_payload"]["scope"] == "current_session"
        assert job["output_payload"]["session_count"] == 1
    followup = json.loads((tmp_path / "review-followup-evidence.json").read_bytes())
    assert followup["mode_key"] == "default" and followup["agent"] == "coordinator"
    assert followup["original_turn"] != followup["future_turn"]
    assert {job["turn_id"] for job in jobs} == {followup["original_turn"], followup["future_turn"]}
    assert observation["sessions"] == 1 and observation["bindings"] == 2
    assert followup["model_calls"] == 4 and followup["current_input_count"] == 1
    assert followup["original_phases"] == ["completed", "completed" if control == "queued_followup" else "unknown"]
    assert observation["removed_objects"] == (16 if control == "queued_followup" else 13)


@pytest.mark.asyncio
async def test_default_mixed_approvals_keep_original_order_after_worker_restart(tmp_path, current_source_release):
    await exercise_default_approvals(tmp_path, current_source_release)
    saved = json.loads((tmp_path / "postgres-finally.json").read_bytes())
    approvals = saved["postgres_approval_table"]
    assert len(approvals) == 2
    by_call = {item["metadata"]["call_id"]: item for item in approvals}
    assert {key: row["status"] for key, row in by_call.items()} == {"A": "denied", "B": "approved"}
    jobs = saved["postgres_tool_job_table"]
    assert len(jobs) == 2
    for key, item in by_call.items():
        job, = [row for row in jobs if row["id"] == item["metadata"]["tool_job_id"]]
        assert job["tool_key"] == "cli-executor"
        if key == "B":
            assert job["status"] == "completed" and job["attempt"] == 1
            assert job["output_payload"]["stdout"].strip() == "DEFAULT_APPROVED_B"
            assert job["output_payload"]["exit_code"] == 0
        else:
            assert job["status"] == "denied" and job["started_at"] is None
    final, = [s["graph_state"] for s in saved["postgres_snapshot_table"] if s["stage"] == "completed"]
    assert (final["mode_key"], final["selected_agent_key"]) == ("default", "coordinator")
    messages = final["framework_messages"]
    assert [m["type"] for m in messages] == ["human", "ai", "tool", "tool", "ai"]
    assert [m["data"]["tool_call_id"] for m in messages[2:4]] == ["A", "B"]
    assert messages[-1]["data"]["content"] == "fixture answer"
    evidence = json.loads((tmp_path / "stream-cleanup.json").read_bytes())
    assert evidence["sessions"] == evidence["bindings"] == 1


def configure_default_worker(settings, directory, release, url, *, delegation):
    case = "delegation" if delegation else "approval"
    store, reference = release
    path = directory / f"{case}-release.json"
    path.write_text(reference.model_dump_json(), encoding="utf-8")
    config = settings.deep_agents
    config.enabled = config.checkpoint_enabled = config.governed_tools_enabled = True
    config.new_turns_enabled = True
    config.read_only_filesystem_enabled = config.cognitive_subagents_enabled = delegation
    config.pilot_mode_keys = ["default"]
    config.release_store, config.release_reference = store, path
    config.message_submission_policy = FrameworkMessageSubmissionPolicy(
        checkpoint_namespace=f"default-{case}:v2", max_calls=4 if delegation else 2,
        max_tokens=1_000_000, deadline_seconds=300)
    models = MySQLModelConfigStore(settings)
    models.initialize()
    model = models.upsert(ModelConfigUpdateRequest(model_name="default-local", provider="openai",
        transport="openai_chat_completions", base_url=url, api_key=uuid4().hex, is_active=True, use_provider_defaults=False,
        capability_overrides=ModelCapabilitiesOverride(streaming=True), max_output_tokens=2048))
    settings.orchestration.agent_task_v2_consumer_group = case + "-" + uuid4().hex[:16]
    queue = RedisTaskQueue(settings.database.redis_url, stream=settings.orchestration.agent_task_v2_stream,
        group=settings.orchestration.agent_task_v2_consumer_group, socket_timeout_seconds=1)
    return model, queue, store, path


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True], ids=["conversation", "local-project"])
async def test_default_delegation_uses_only_the_current_project_scope(tmp_path, current_source_release, scoped):
    transport = "openai_chat_completions"
    source = tmp_path / "project" / "example.py"
    source.parent.mkdir()
    source.write_text("VALUE = 71\n", encoding="utf-8")
    researcher = "code-review-researcher"
    child_result = "example.py contains VALUE = 71"
    answer = "The fixed value is 71." if scoped else "Ordinary conversation."

    def respond(body):
        index = len(requests)
        if scoped and index == 1:
            reply = providers._tool_reply(transport, tool_calls=[("delegate", "task", {
                "description": "Read /example.py and report VALUE.", "subagent_type": researcher})])
        elif scoped and index == 2:
            reply = providers._tool_reply(transport, tool_calls=[("read", "read_file", {"file_path": "/example.py"})])
        else:
            reply = providers._reply(transport)
            reply["choices"][0]["message"]["content"] = child_result if index == 3 else answer
        reply["id"] = f"chatcmpl_default_scope_{index}"
        return reply

    with providers._provider(transport, response_factory=respond) as (url, requests):
        async with owned_stream_runtime(tmp_path) as (settings, processes, _, _, _):
            model, queue, store, path = configure_default_worker(
                settings, tmp_path, current_source_release, url, delegation=True)
            await queue.connect()
            try:
                processes.env = child_environment(settings)
                port = free_port()
                api = processes.start("default-api", "-m", "uvicorn", "src.main:app",
                    "--host", "127.0.0.1", "--port", str(port))
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/api/v1", timeout=60) as client:
                    await wait_api(client, api)
                    project = await client.post("/projects", json={"project_key": "delegate-" + uuid4().hex,
                        "name": "Current scope fixture"})
                    assert project.status_code == 201
                    created = await client.post("/sessions", json={"mode_key": "default", "project_id": project.json()["id"]})
                    assert created.status_code == 200
                    base = "/sessions/" + created.json()["id"]
                    context = {"requested_tool_keys": ["session-history"]}
                    if scoped:
                        context["project_source"] = {"source_type": "local", "root_path": str(source.parent)}
                    response = await client.post(base + "/messages", json={"mode_key": "default",
                        "agent_key": "coordinator", "model_key": model.key, "context": context,
                        "content": "Delegate a check of example.py." if scoped else "Please greet me.",
                        "metadata": {"client_message_id": "default-scope"}})
                    assert response.status_code == 202
                    task = response.json()["task"]
                    binding = RuntimeBinding.model_validate(task["runtime_binding"])
                    assert binding.runtime_kind == "deepagents"
                    assert await PostgresTaskOutbox(settings).relay_once(queue, limit=10) == 1
                    worker = processes.start("default-scope", "-m", "src.cli.run_agent_v2_worker", "--once",
                        "--worker-id", "default-scope", "--release-store", str(store), "--release-reference", str(path))
                    assert await processes.wait(worker, timeout=300) == 0
                    assert not await queue.pending()
                    detail = (await client.get(base)).json()
                    events = (await client.get(base + "/events/history?limit=500")).json()
                    assert detail["status"] == "completed", (detail["status"], len(requests), [e["type"] for e in events])
                    assert [m["content"] for m in detail["messages"] if m["role"] == "assistant"] == [answer]
                    assert (await client.get(base + "/tool-jobs")).json() == []
                    ledger = await PostgresFrameworkModelCalls(settings).snapshot(binding)
                    assert len(requests) == ledger.reserved_calls == (4 if scoped else 1)
                    assert ledger.actual_tokens == 10 * len(requests)
                    assert all(call.phase == "completed" for call in ledger.calls)
                    children = [call.intent for call in ledger.calls if call.intent.purpose == "subagent"]
                    lifecycle = [e for e in events if e["type"].startswith("graph.subagent_")]
                    tools = [{t["function"]["name"] for t in req["body"].get("tools", [])} for req in requests]
                    assert "session-history" in tools[0]
                    readonly = {"read_file", "ls", "glob", "grep"}
                    if scoped:
                        assert readonly | {"task"} <= tools[0]
                        assert tools[1] == tools[2] == readonly
                        assert len(children) == 2 and len({c.branch_id for c in children}) == 1
                        assert all(c.parent_branch_id == "root" for c in children)
                        assert [e["type"] for e in lifecycle] == ["graph.subagent_started", "graph.subagent_completed"]
                        assert all(e["payload"]["subagent_name"] == researcher and not e["payload"]["persistent_worker"]
                            and e["payload"]["turn_id"] == task["turn_id"] for e in lifecycle)
                        for req, call_id, result in ((requests[2], "read", "VALUE = 71"), (requests[3], "delegate", child_result)):
                            tool, = [row for row in req["body"]["messages"] if row["role"] == "tool"]
                            assert tool["tool_call_id"] == call_id and result in tool["content"]
                    else:
                        assert not tools[0] & (readonly | {"task"})
                        assert not children and not lifecycle
                    assert "".join(e["payload"]["delta"] for e in events if e["type"] == "assistant.stream.delta") == answer
                    assert source.read_text(encoding="utf-8") == "VALUE = 71\n"
                    with postgres_connect(settings) as connection, connection.cursor() as cur:
                        cur.execute(f"SELECT id,status FROM {settings.database.postgres_agent_task_table} WHERE session_id=%s",
                            (created.json()["id"],))
                        assert cur.fetchall() == [{"id": task["id"], "status": "completed"}]
            finally:
                await queue.close()
    saved = json.loads((tmp_path / "postgres-finally.json").read_bytes())
    assert saved["postgres_tool_job_table"] == saved["postgres_approval_table"] == []
    state, = [s["graph_state"] for s in saved["postgres_snapshot_table"] if s["stage"] == "completed"]
    assert (state["mode_key"], state["selected_agent_key"]) == ("default", "coordinator")
    frozen = state["context_bundle"]["framework_harness_settings"]
    assert frozen["read_only_filesystem_enabled"] is frozen["cognitive_subagents_enabled"] is scoped
    assert [m["type"] for m in state["framework_messages"]] == (
        ["human", "ai", "tool", "ai"] if scoped else ["human", "ai"])


async def exercise_default_approvals(directory, release):
    transport = "openai_chat_completions"
    calls = [(key, "cli-executor", {"shell": "powershell", "command": "Write-Output " + marker})
        for key, marker in (("A", "DEFAULT_DENIED_A"), ("B", "DEFAULT_APPROVED_B"))]
    reply = providers._tool_reply(transport, tool_calls=calls)
    reply["id"] = "chatcmpl_default_pair"
    with providers._provider(transport, first_reply=reply) as (url, requests):
        async with owned_stream_runtime(directory) as (settings, processes, _, _, _):
            model, queue, store, path = configure_default_worker(
                settings, directory, release, url, delegation=False)
            await queue.connect()
            try:
                port = free_port()
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/api/v1", timeout=60) as client:
                    async def start_api(name):
                        processes.env = child_environment(settings)
                        child = processes.start(name, "-m", "uvicorn", "src.main:app",
                            "--host", "127.0.0.1", "--port", str(port))
                        await wait_api(client, child)
                        return child

                    async def post(route, body, status=202):
                        response = await client.post(route, json=body)
                        assert response.status_code == status, (route, response.status_code, response.text)
                        return response.json()

                    async def get(suffix=""):
                        response = await client.get(base + suffix)
                        response.raise_for_status()
                        return response.json()

                    async def worker(name):
                        await PostgresTaskOutbox(settings).relay_once(queue, limit=10)
                        child = processes.start(name, "-m", "src.cli.run_agent_v2_worker", "--once",
                            "--worker-id", name, "--release-store", str(store), "--release-reference", str(path))
                        assert await processes.wait(child, timeout=300) == 0
                        assert not await queue.pending()

                    api = await start_api("default-api")
                    project = await post("/projects", {"project_key": "default-" + uuid4().hex,
                        "name": "Default approval fixture"}, 201)
                    session = await post("/sessions", {"mode_key": "default", "project_id": project["id"]}, 200)
                    base = "/sessions/" + session["id"]
                    message = await post(base + "/messages", {"mode_key": "default", "agent_key": "coordinator",
                        "model_key": model.key, "content": "Print the two fixed local markers only after approval.",
                        "context": {"requested_tool_keys": ["cli-executor"]},
                        "metadata": {"client_message_id": "default-pair"}})
                    task = message["task"]
                    binding = RuntimeBinding.model_validate(task["runtime_binding"])
                    assert binding.runtime_kind == "deepagents"
                    await worker("default-message")
                    waiting = await get()
                    assert waiting["status"] == "waiting_approval" and len(requests) == 1
                    assert "cli-executor" in {t["function"]["name"] for t in requests[0]["body"]["tools"]}
                    pending = waiting["pending_approvals"]
                    assert len(pending) == 2
                    by_call = {a["metadata"]["call_id"]: a for a in pending}
                    assert len({a["metadata"]["deep_agent_interrupt_id"] for a in pending}) == 2
                    for key, name, arguments in calls:
                        approval = by_call[key]
                        assert approval["tool_key"] == name and approval["metadata"]["arguments"] == arguments
                        assert approval["metadata"]["framework_binding_id"] == binding.binding_id
                    jobs = await get("/tool-jobs")
                    assert len(jobs) == 2 and all(j["status"] == "waiting_approval" and j["started_at"] is None for j in jobs)
                    budgets = PostgresFrameworkModelCalls(settings)
                    initial = await budgets.snapshot(binding)
                    assert initial.reserved_calls == 1
                    await processes.stop(api)
                    settings.deep_agents.pilot_mode_keys = []
                    await start_api("default-rollback-api")
                    assert (await get())["pending_approvals"] == pending
                    decisions = {}
                    for key, choice in (("B", "approved"), ("A", "denied")):
                        route = base + "/approvals/" + by_call[key]["id"]
                        body = {"decision": choice, "client_request_id": uuid4().hex}
                        continuation = (await post(route, body))["task"]
                        assert continuation["runtime_binding"] == task["runtime_binding"]
                        assert continuation["turn_id"] == task["turn_id"] and continuation["operation"] == "approval_resume"
                        decisions[key] = continuation["id"]
                        retry = await post(route, dict(body, client_request_id=uuid4().hex))
                        assert retry["task"]["id"] == continuation["id"]
                        await post(route, {"decision": "approved" if choice == "denied" else "denied"}, 409)
                        await worker("default-resume-" + key)
                        if key == "B":
                            partial = await get()
                            assert partial["status"] == "waiting_approval"
                            assert [a["id"] for a in partial["pending_approvals"]] == [by_call["A"]["id"]]
                            assert len(requests) == 1 and await budgets.snapshot(binding) == initial
                            partial_jobs = {j["id"]: j for j in await get("/tool-jobs")}
                            assert partial_jobs[by_call["A"]["metadata"]["tool_job_id"]]["started_at"] is None
                            approved = partial_jobs[by_call["B"]["metadata"]["tool_job_id"]]
                            assert approved["status"] == "completed" and approved["attempt"] == 1
                    complete = await get()
                    assert complete["status"] == "completed" and not complete["pending_approvals"]
                    final = await budgets.snapshot(binding)
                    assert final.reserved_calls == len(requests) == 2 and final.actual_tokens == 20
                    tools = [row for row in requests[1]["body"]["messages"] if row["role"] == "tool"]
                    assert [row["tool_call_id"] for row in tools] == ["A", "B"]
                    assert "exit code 0" in tools[1]["content"]
                    history = "/events/history?limit=500"
                    events = await get(history)
                    for event in ("approval.resolved", "approval.continuation_queued"):
                        assert [e["payload"]["approval_id"] for e in events if e["type"] == event] == [
                            by_call[key]["id"] for key in ("B", "A")]
                    # SessionService emits one persistence event per invocation,
                    # including the two nonterminal waits in this same Turn.
                    outcomes = [e["payload"] for e in events if e["type"] == "turn.completed"]
                    assert [(e["turn_id"], e["session_status"], e["approval_count"]) for e in outcomes] == [
                        (task["turn_id"], "waiting_approval", 2), (task["turn_id"], "waiting_approval", 1),
                        (task["turn_id"], "completed", 0)]
                    settled_jobs = await get("/tool-jobs")
                    assert approved in settled_jobs

                    def originals():
                        journal = FrameworkApprovalJournal(settings)
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            receipts = [journal.get_receipt_in_transaction(cur, by_call[key]["id"]) for key in ("B", "A")]
                            assert all(r.state == "delivered" and r.applied_at is not None for r in receipts)
                            cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} "
                                "WHERE session_id=%s ORDER BY id", (session["id"],))
                            tasks = cur.fetchall()
                            assert {t["id"] for t in tasks} == {task["id"], *decisions.values()}
                            cur.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} "
                                "WHERE stream=%s ORDER BY id", (queue.stream,))
                            deliveries = [row["payload"] for row in cur.fetchall()]
                            assert [d["task_id"] for d in deliveries] == [task["id"], decisions["B"], decisions["A"]]
                            return receipts, tasks, deliveries

                    before = originals()
                    repeated = await post(base + "/approvals/" + by_call["A"]["id"], {"decision": "denied"})
                    assert repeated["task"]["id"] == decisions["A"]
                    await queue.enqueue(before[2][-1])
                    await worker("default-terminal-replay")
                    assert originals() == before and await budgets.snapshot(binding) == final
                    replayed = await get()
                    # list_turn stamps one statement_timestamp() per GET. All
                    # persisted fields, including decision times, must be exact.
                    progress = complete["framework_approval_progress"]
                    assert len(progress) == 2 and all(row["phase"] == "applied" for row in progress)
                    assert {row["approval_id"]: row["outcome"] for row in progress} == {
                        by_call["B"]["id"]: "tool_result", by_call["A"]["id"]: "rejected"}
                    prior_time, = {row["observed_at"] for row in progress}
                    read_time, = {row["observed_at"] for row in replayed["framework_approval_progress"]}
                    assert datetime.fromisoformat(read_time) > datetime.fromisoformat(prior_time)
                    assert replayed == {**complete, "framework_approval_progress": [
                        {**row, "observed_at": read_time} for row in progress]}
                    assert await get(history) == events
                    assert await get("/tool-jobs") == settled_jobs and len(requests) == 2
                    (directory / "default-approval.json").write_text(json.dumps({
                        "binding": binding.binding_id, "turn": task["turn_id"], "decisions": decisions,
                        "wire_order": [row["tool_call_id"] for row in tools], "model_calls": len(requests),
                        "outcomes": [[e["session_status"], e["approval_count"]] for e in outcomes],
                        "actual_tokens": final.actual_tokens, "events": len(events),
                        "receipts": [r.model_dump(mode="json") for r in before[0]],
                    }, indent=2), encoding="utf-8")
            finally:
                await queue.close()
