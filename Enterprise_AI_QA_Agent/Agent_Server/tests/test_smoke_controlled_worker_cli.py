"""Production APIs and independent original Workers execute a fixed Smoke case.

SDK/graph, PG/MySQL/Redis and scoped RustFS are real. Planning/model replies
and the loopback health target are synthetic, with no supplier quality claim.
"""
from copy import deepcopy
import asyncio
import hashlib
import json
import os
from uuid import uuid4

import httpx
import pytest
from langchain_core.messages import messages_to_dict
from redis.asyncio import Redis

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.application.deep_agents.native_terminal import collect_native_terminal
from src.application.runtime.controlled_case_adapter import ControlledCaseGraphAdapter
from src.core.config import FrameworkMessageSubmissionPolicy
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.modes.smoke_testing_mode.runtime import SmokeTestingModeRuntime
from src.runtime.framework_event_completion import original_checkpoint_source
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.schemas.controlled_case_graph_input import parse_controlled_graph_input
from src.schemas.framework_model_call import FrameworkModelCallRecord
from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.settings import ModelConfigUpdateRequest
from tests.test_case_planning import finish, item
from tests.test_code_review_execution_cli import (
    kill_review_at_gate, review_sql_gate, wait_review_expiry, wait_review_gate,
)
from tests.test_execution_worker_cli import child_environment, free_port, wait_api
from tests.test_framework_chat_models import _provider, _reply
from tests.test_framework_release_binding import current_source_release
from tests.test_smoke_controlled_case import graph_replies, health_target
from tests.test_smoke_execution_worker_cli import _smoke_runtime
from tests.test_smoke_frozen_plan import health_plan


pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.skipif(any(os.getenv(key) != "1" for key in (
        "RUN_LIVE_EXECUTION_CLI_TESTS", "RUN_LIVE_RUSTFS_TESTS",
    )), reason="requires owned production API/CLI processes, isolated stores and scoped RustFS"),
]
TRANSPORT = "openai_chat_completions"


@pytest.mark.parametrize("decision,http_status", [("approved", 200), ("approved", 500), ("denied", 200)])
async def test_production_smoke_uses_formal_outbox_native_approval_and_worker_cli(
        tmp_path, current_source_release, decision, http_status, *, boundary="complete", regression=False):
    assert boundary in {"complete", "settlement_rollback"}
    assert not regression or (boundary == "complete" and decision == "approved" and http_status == 500)
    redis_url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL", "").strip()
    assert redis_url, "an explicit test Redis is required"
    arguments, planning_requests = {}, []
    respond_graph = []
    errors = []

    def respond(body):
        try:
            if not planning_requests:
                context = json.loads(next(message["content"] for message in body["messages"] if message["role"] == "user"))
                selected = item(context, "controlled-smoke-health", key="target")
                reply = _reply(TRANSPORT)
                reply["choices"][0]["message"]["content"] = json.dumps(finish(selected))
                planning_requests.append(deepcopy(body))
                return reply
            return respond_graph[0](body)
        except Exception as exc:
            errors.append(type(exc).__name__)
            raise

    with health_target(http_status, following_status=200 if regression else None) as (target, effects), _provider(
            TRANSPORT, response_factory=respond) as (url, sends):
        async with _smoke_runtime(tmp_path, redis_url, object_patterns=("framework-models/*",)) as (
                settings, processes, run_queue, objects, _owned_objects):
            release_store, release_reference = current_source_release
            reference_path = tmp_path / "verified-release-reference.json"
            reference_path.write_text(release_reference.model_dump_json(), encoding="utf-8")
            settings.orchestration.agent_task_v2_stream = "qa:test:" + uuid4().hex + ":smoke:v2"
            settings.orchestration.agent_task_v2_consumer_group = "smoke-" + uuid4().hex[:12]
            settings.orchestration.turn_execution_lease_seconds = 20
            settings.orchestration.turn_execution_heartbeat_seconds = 2
            settings.orchestration.resource_default_lease_seconds = 20
            settings.deep_agents.enabled = True
            settings.deep_agents.checkpoint_enabled = True
            settings.deep_agents.governed_tools_enabled = True
            settings.deep_agents.controlled_case_execution_enabled = True
            settings.deep_agents.new_turns_enabled = True
            settings.deep_agents.pilot_mode_keys = ["smoke_testing"]
            settings.deep_agents.controlled_case_submission_policy = FrameworkMessageSubmissionPolicy(
                checkpoint_namespace="controlled-smoke-cli:v2", max_calls=8, max_tokens=1_000_000, deadline_seconds=900)
            settings.deep_agents.release_store = release_store
            settings.deep_agents.release_reference = reference_path
            processes.env = child_environment(settings)
            models = MySQLModelConfigStore(settings)
            models.initialize()
            model = models.upsert(ModelConfigUpdateRequest(
                model_name="controlled-smoke-cli", provider="openai", transport=TRANSPORT,
                base_url=url, api_key=uuid4().hex, is_active=True, use_provider_defaults=False,
                capability_overrides=ModelCapabilitiesOverride(streaming=False), max_output_tokens=2048))
            api_port = free_port()
            api = processes.start("controlled-smoke-api", "-m", "uvicorn", "src.main:app",
                "--host", "127.0.0.1", "--port", str(api_port))
            queue = RedisTaskQueue(settings.database.redis_url,
                stream=settings.orchestration.agent_task_v2_stream,
                group=settings.orchestration.agent_task_v2_consumer_group, socket_timeout_seconds=1)
            await queue.connect()
            session_event_keys = set()
            scenario_prefix = [""]
            try:
                async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{api_port}/api/v1", timeout=60) as client:
                    await wait_api(client, api)
                    async def post(path, payload, status=200):
                        response = await client.post(path, json=payload)
                        assert response.status_code == status, (response.status_code, response.text, errors)
                        return response.json()
                    async def get(path):
                        response = await client.get(path)
                        assert response.status_code == 200, (response.status_code, response.text)
                        return response.json()
                    def start_worker(name, *, formal=True):
                        name = scenario_prefix[0] + name
                        module = "src.cli.run_agent_v2_worker" if formal else "src.cli.run_redis_worker"
                        extra = ("--release-store", str(release_store), "--release-reference", str(reference_path)) if formal else ()
                        return processes.start(name, "-m", module, "--once", "--worker-id", name, *extra)
                    async def worker(name, *, formal=True):
                        process = start_worker(name, formal=formal)
                        assert await processes.wait(process, timeout=240) == 0
                        return process.pid
                    async def drained(selected):
                        assert not await selected.pending()
                        probe = Redis.from_url(settings.database.redis_url, decode_responses=True)
                        try:
                            group, = [row for row in await probe.xinfo_groups(selected.stream) if row["name"] == selected.group]
                            assert group["last-delivered-id"] == (await probe.xinfo_stream(selected.stream))["last-generated-id"]
                            assert await probe.xlen(selected.stream + ":dead_letter") == 0
                        finally:
                            await probe.aclose()

                    project = await post("/projects", {"project_key": "controlled-smoke-" + uuid4().hex[:12],
                        "name": "Controlled Smoke CLI", "base_url": target}, 201)
                    plan = health_plan(target)
                    plan.project_scope = project["id"]
                    fixed_content = {"objective": "Execute only the reviewed health plan",
                        "smoke_plan": plan.model_dump(mode="json"), "expected_status": 200}
                    smoke = SmokeTestingModeRuntime(settings=settings, artifact_storage_service=objects)
                    await smoke._plan_store.initialize()
                    saved_plan, warnings = await smoke._plan_store.save_plan_version(plan)
                    assert warnings == [] and saved_plan.plan_id == plan.plan_id
                    arguments.update(action="execute_approved_plan", plan_id=plan.plan_id,
                        plan_version=plan.version, _case_action={"item_key": "target"})
                    case = await post(f"/projects/{project['id']}/test-cases", {
                        "case_key": "controlled-smoke-health", "title": "Reviewed health",
                        "mode_key": "smoke_testing", "case_type": "json", "content_json": fixed_content,
                        "execution_notes": "Keep the fixed plan, target, assertions and selected cases.",
                        "source_refs": [{"source_type": "manual", "source_id": "controlled-smoke-cli"}],
                        "model_key": "manual", "prompt_version": "manual-v1", "skill_versions": {"manual": "v1"},
                    }, 201)
                    case_id, version_id = case["case"]["id"], case["version"]["id"]
                    await post(f"/test-cases/{case_id}/submit-review", {})
                    await post(f"/test-cases/{case_id}/activate", {})
                    policy = await client.put(f"/projects/{project['id']}/case-plans/policy",
                        json={"action_binding_protocol": "case-action-binding-v1"})
                    assert policy.status_code == 200, policy.text
                    planned = await post(f"/projects/{project['id']}/case-plans", {
                        "objective": fixed_content["objective"], "model_key": model.key, "candidate_case_ids": [case_id],
                    }, 201)
                    assert planned["status"] == "planned" and len(planning_requests) == 1
                    detail = await post(f"/projects/{project['id']}/case-plans/{planned['id']}/runs",
                        {"creation_key": "controlled-smoke-cli", "mode_key": "smoke_testing"}, 201)
                    async def execute_run(detail, http_status, *, generation=0):
                        scenario_prefix[0] = "regression-" if generation else ""
                        sends_before, effects_before = len(sends), deepcopy(effects)
                        assert sends_before == 1 + 2 * generation
                        assert effects_before == ([{"path": "/health", "status": 500}] if generation else [])
                        expected_effects = effects_before + (
                            [{"path": "/health", "status": http_status}] if decision == "approved" else [])
                        response, graph_requests, graph_references = graph_replies(TRANSPORT, arguments, decision)
                        respond_graph[:] = [response]
                        run_id, selected = detail["run"]["id"], detail["items"][0]
                        assert selected["case_version_id"] == version_id
                        assert await PostgresTaskOutbox(settings).relay_once(run_queue, limit=1) == 1
                        run_pid = await worker("controlled-smoke-run-initial", formal=False)
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE run_item_id=%s",
                                (selected["id"],))
                            initial, = [dict(row) for row in cur.fetchall()]
                        assert initial["operation"] == "case_execute" and initial["status"] == "queued"
                        assert initial["attempt_no"] == 0 and initial["runtime_binding"]["runtime_kind"] == "langgraph"
                        assert initial["input_payload"]["case_execution_input"]["context"]["steps"][0]["content_json"] == fixed_content
                        binding = RuntimeBinding.model_validate(initial["runtime_binding"])
                        assert binding.release_reference == release_reference
                        session_events = "qa:session:" + binding.session_id + ":events"
                        session_event_keys.add(session_events)
                        assert len(sends) == sends_before and graph_requests == [] and effects == effects_before
                        assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
                        initial_pid = await worker("controlled-smoke-v2-initial")
                        waiting_detail = await get("/runs/" + run_id)
                        waiting, = waiting_detail["items"]
                        assert waiting["status"] == "waiting_approval" and waiting["approval_id"]
                        assert waiting_detail["results"] == [] and len(graph_requests) == 1 and effects == effects_before
                        await drained(queue)
                        accepted = await post(f"/run-items/{selected['id']}/approval", {
                            "approval_id": waiting["approval_id"], "decision": decision}, 202)
                        assert accepted["task"]["operation"] == "case_approval"
                        assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
                        lost_task_id, lost_identity, retained = None, None, None
                        recovery_pids = []
                        def terminal_material():
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                                cur.execute(f"SELECT record FROM {settings.database.postgres_test_run_attempt_table} WHERE run_item_id=%s",
                                    (selected["id"],))
                                record, = [row["record"] for row in cur.fetchall()]
                                value = {"checkpoint": record["checkpoint_payload"]}
                                for table in (settings.database.postgres_snapshot_table, settings.database.postgres_tool_job_table,
                                        settings.database.postgres_tool_artifact_table,
                                        settings.database.postgres_agent_task_table + "_model_call"):
                                    cur.execute(f"SELECT to_jsonb(t) AS row FROM {table} t ORDER BY to_jsonb(t)::text")
                                    value[table] = [row["row"] for row in cur.fetchall()]
                                for table in ("checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                                    name = settings.deep_agents.checkpoint_schema + "." + table
                                    cur.execute(f"SELECT to_jsonb(t) AS row FROM {name} t ORDER BY to_jsonb(t)::text")
                                    value[name] = [row["row"] for row in cur.fetchall()]
                                return value
                        def original_producer_identity():
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                material = []
                                for table, column, identity in (
                                    (settings.database.postgres_agent_task_table, "id", lost_task_id),
                                    (settings.database.postgres_agent_attempt_table, "task_id", lost_task_id),
                                    (settings.database.postgres_agent_task_table + "_runtime", "binding_id", binding.binding_id),
                                ):
                                    cur.execute(f"SELECT to_jsonb(t) AS row FROM {table} t WHERE {column}=%s ORDER BY to_jsonb(t)::text",
                                        (identity,))
                                    rows = [row["row"] for row in cur.fetchall()]
                                    assert len(rows) == 1
                                    material.extend(rows)
                                return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
                        if boundary == "settlement_rollback":
                            assert decision == "approved"
                            async with review_sql_gate(settings, settings.database.postgres_event_table,
                                    "INSERT", "NEW.type='test_run.case_settled'") as blocker:
                                child = start_worker("controlled-smoke-approval-killed")
                                approval_pid = child.pid
                                observed = await wait_review_gate(settings, child, blocker, timeout_seconds=240)
                                retained = terminal_material()
                                assert retained["checkpoint"]["schema_version"] == 12
                                assert retained["checkpoint"]["assessment"]["completion"]["status"] == (
                                    "passed" if http_status == 200 else "blocked")
                                assert (await get("/runs/" + run_id))["results"] == []
                                assert len(graph_requests) == 2 and len(sends) == sends_before + 2
                                assert effects == expected_effects
                                (tmp_path / "smoke-settlement-before-loss.json").write_text(json.dumps({
                                    "boundary": boundary, "worker_pid": child.pid, "blocked_backend": dict(observed),
                                    "originals": retained, "http": effects, "model_requests": len(sends),
                                }, indent=2), encoding="utf-8")
                                await kill_review_at_gate(settings, processes, child, observed, blocker)
                            lost_task_id = accepted["task"]["id"]
                            assert terminal_material() == retained
                            await wait_review_expiry(settings, binding.session_id)
                            recovery_pids.append(await worker("controlled-smoke-recovery-admission"))
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute(f"SELECT id,status,attempt_no,parent_task_id FROM {settings.database.postgres_agent_task_table} "
                                    "WHERE operation='case_settle' AND run_item_id=%s", (selected["id"],))
                                successor, = [dict(row) for row in cur.fetchall()]
                                assert successor["status"] == "queued" and successor["attempt_no"] == 0
                                assert successor["parent_task_id"] == lost_task_id
                                cur.execute(f"SELECT status,attempt_no,error_code FROM {settings.database.postgres_agent_task_table} WHERE id=%s",
                                    (lost_task_id,))
                                assert dict(cur.fetchone()) == {"status": "recovery_required", "attempt_no": 1,
                                    "error_code": "execution_owner_expired"}
                            lost_identity = original_producer_identity()
                            assert terminal_material() == retained
                            assert len(sends) == sends_before + 2 and effects == expected_effects
                            assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
                            recovery_pids.append(await worker("controlled-smoke-recovery-settlement"))
                            assert terminal_material() == retained and original_producer_identity() == lost_identity
                            assert len(sends) == sends_before + 2 and len(graph_requests) == 2
                            assert effects == expected_effects
                        else:
                            approval_pid = await worker("controlled-smoke-v2-approval")
                        completed = await get("/runs/" + run_id)
                        assert completed["run"]["status"] == "completed", completed
                        result, = completed["results"]
                        expected = "passed" if decision == "approved" and http_status == 200 else "blocked"
                        assert result["status"] == expected and result["verification_ids"]
                        assert result["case_version_id"] == version_id and result["run_item_id"] == selected["id"]
                        assert effects == expected_effects
                        assert errors == [] and len(graph_requests) == 2 and len(sends) == sends_before + 2
                        assert len({api.pid, run_pid, initial_pid, approval_pid, os.getpid(), *recovery_pids}) == (
                            7 if lost_task_id else 5)
                        await drained(queue)
                        assert len(await run_queue.pending()) == 1
                        await asyncio.sleep(1.1)
                        await worker("controlled-smoke-run-deferred", formal=False)
                        await drained(run_queue)
                        assert await get("/runs/" + run_id) == completed

                        def originals():
                            tables = [settings.database.postgres_session_table, settings.database.postgres_message_table,
                                settings.database.postgres_snapshot_table, settings.database.postgres_event_table,
                                settings.database.postgres_approval_table, settings.database.postgres_tool_job_table,
                                settings.database.postgres_tool_artifact_table, settings.database.postgres_test_run_table,
                                settings.database.postgres_test_run_item_table, settings.database.postgres_test_run_attempt_table,
                                settings.database.postgres_test_case_result_table, settings.database.postgres_agent_task_table,
                                settings.database.postgres_agent_attempt_table,
                                settings.database.postgres_agent_task_table + "_runtime",
                                settings.database.postgres_agent_task_table + "_model_call"]
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                                material = {}
                                for table in tables:
                                    cur.execute(f"SELECT to_jsonb(t) AS row FROM {table} t ORDER BY to_jsonb(t)::text")
                                    material[table] = [row["row"] for row in cur.fetchall()]
                                cur.execute(f"SELECT record FROM {settings.database.postgres_test_run_attempt_table} WHERE run_item_id=%s",
                                    (selected["id"],))
                                attempt, = [row["record"] for row in cur.fetchall()]
                                cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE run_item_id=%s ORDER BY sequence,id",
                                    (selected["id"],))
                                tasks = [dict(row) for row in cur.fetchall()]
                                cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} WHERE metadata->>'run_item_id'=%s",
                                    (selected["id"],))
                                job, = [dict(row) for row in cur.fetchall()]
                            return material, attempt, tasks, job

                        material, attempt, tasks, job = originals()
                        assert [task["operation"] for task in tasks] == ["case_execute", "case_approval", *(["case_settle"] if lost_task_id else [])]
                        assert all(task["status"] == ("recovery_required" if task["id"] == lost_task_id else "completed")
                            and task["attempt_no"] == 1 for task in tasks)
                        assert job["tool_key"] == "smoke-suite-runner"
                        assert job["status"] == (("completed" if http_status == 200 else "failed") if decision == "approved" else "denied")
                        assert job["input_payload"] == arguments
                        assert attempt["checkpoint_version"] == (12 if lost_task_id else 13)
                        checkpoint = attempt["checkpoint_payload"]
                        asset = checkpoint["runtime_result_asset"]
                        assert checkpoint["assessment"]["completion"]["status"] == result["status"]
                        if lost_task_id:
                            receipt = tasks[-1]["result_payload"]["case_recovery_settlement_receipt"]
                            assert receipt["scope"] == "controlled_case_recovery_settlement_only"
                            assert receipt["origin_task_id"] == lost_task_id and receipt["result_id"] == result["id"]
                            assert receipt["assessment_sha256"] == checkpoint["assessment"]["asset_sha256"]
                            assert original_producer_identity() == lost_identity and terminal_material() == retained
                        else:
                            assert checkpoint["settlement"]["result_id"] == result["id"]
                        fixed_execution = asset["runtime_result"]["state"]["context_bundle"]["case_execution"]
                        assert fixed_execution["steps"][0]["content_json"] == fixed_content
                        assert fixed_execution["run_id"] == run_id and fixed_execution["run_item_id"] == selected["id"]
                        provider = DeepAgentCheckpointProvider(settings)
                        def forbidden(*_args, **_kwargs):
                            pytest.fail("Terminal reader reached an executable model/policy port")
                        adapter = ControlledCaseGraphAdapter(model_resolver=forbidden,
                            checkpointer_factory=provider.open, model_call_policy=None)
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            producer, = [task for task in tasks if task["id"] == asset["task_id"]]
                            source = original_checkpoint_source(cur, settings, binding, producer, asset["owner_epoch"])
                        try:
                            original_input = parse_controlled_graph_input(initial["input_payload"]["case_execution_input"]["graph_input"])
                            async with adapter.open_native_reader(original_input, source=source) as (graph, reader):
                                native = await collect_native_terminal(graph, reader, {"configurable": {"thread_id": binding.thread_id}})
                            messages = messages_to_dict(native.values["messages"])
                            assert [message["type"] for message in messages] == ["human", "ai", "tool", "ai"]
                            assert messages == asset["runtime_result"]["state"]["framework_messages"]
                            assert messages == asset["runtime_result"]["snapshot"]["graph_state"]["framework_messages"]
                            assert messages[:1] == original_input.framework_messages
                            assert native.values["messages"][2].tool_call_id == native.values["messages"][1].tool_calls[0]["id"]
                        finally:
                            await provider.close()

                        all_ledger = material[settings.database.postgres_agent_task_table + "_model_call"]
                        assert len(all_ledger) == 2 * (generation + 1)
                        ledger = [row for row in all_ledger if row["record"]["binding_id"] == binding.binding_id]
                        assert len(ledger) == 2
                        verified_objects = {}
                        for row in ledger:
                            call = FrameworkModelCallRecord.model_validate(row["record"])
                            assert call.phase == "completed" and call.settled_response_id
                            wire, = call.wire_observations
                            assert wire.response_complete and wire.response_status_code == 200
                            for ref in [call.request, *[v.response for v in call.response_observations], wire.request, wire.response]:
                                raw = (await objects.read_object_uri(ref.storage_uri))["content"]
                                assert len(raw) == ref.size_bytes and hashlib.sha256(raw).hexdigest() == ref.sha256
                                verified_objects[ref.storage_uri] = raw
                        assert len(verified_objects) == 8
                        smoke_objects = {}
                        if decision == "approved":
                            output = job["output_payload"]
                            assert output["storage_warnings"] == []
                            assert output["run_result"]["case_results"][0]["evidence"][0]["status_code"] == http_status
                            for uri in output["run_result"]["rustfs_uris"].values():
                                smoke_objects[uri] = (await objects.read_object_uri(uri))["content"]
                            assert len(smoke_objects) == 4
                            manifest = json.loads(smoke_objects[output["run_result"]["rustfs_uris"]["evidence_manifest_uri"]])
                            assert manifest["case_results"] == output["run_result"]["case_results"]
                            assert manifest["run_id"] == output["run_result"]["run_id"]
                        else:
                            assert job["started_at"] is None and graph_references == []

                        before = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
                        for index, task in enumerate(tasks):
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} "
                                    "WHERE stream=%s AND payload->>'task_id'=%s", (queue.stream, task["id"]))
                                delivery, = [row["payload"] for row in cur.fetchall()]
                            await queue.enqueue(delivery)
                            await worker("controlled-smoke-terminal-replay-" + str(index))
                            await drained(queue)
                        after, *_ = originals()
                        assert hashlib.sha256(json.dumps(after, sort_keys=True).encode()).hexdigest() == before
                        assert await get("/runs/" + run_id) == completed
                        assert len(graph_requests) == 2 and len(sends) == sends_before + 2
                        assert effects == expected_effects
                        if lost_task_id:
                            assert original_producer_identity() == lost_identity and terminal_material() == retained
                        for uri, raw in {**verified_objects, **smoke_objects}.items():
                            assert (await objects.read_object_uri(uri))["content"] == raw
                        evidence_name = ("controlled-smoke-cli-" + ("original" if generation == 0 else "regression")
                            if regression else "controlled-smoke-cli")
                        (tmp_path / (evidence_name + ".json")).write_text(json.dumps({
                            "scope": "production API + original independent Run/Agent-v2 CLI; synthetic loopback model/health",
                            "decision": decision, "http_status": http_status, "status": result["status"], "boundary": boundary,
                            "run_id": run_id, "run_item_id": selected["id"], "case_version_id": version_id,
                            "result_id": result["id"], "http": effects, "run_http": effects[len(effects_before):],
                            "model_requests": len(sends), "run_model_requests": len(sends) - sends_before,
                            "planning_requests": len(planning_requests), "graph_requests": len(graph_requests),
                            "pids": [os.getpid(), api.pid, run_pid, initial_pid, approval_pid, *recovery_pids],
                            "lost_task_id": lost_task_id, "lost_original_identity_sha256": lost_identity,
                            "checkpoint_version": attempt["checkpoint_version"],
                            "native_messages": messages, "native_proof": native.proof.model_dump(mode="json"),
                            "original_rows_sha256": before, "replay_additional_calls": 0,
                            "model_objects": {uri: hashlib.sha256(raw).hexdigest() for uri, raw in verified_objects.items()},
                            "smoke_objects": {uri: hashlib.sha256(raw).hexdigest() for uri, raw in smoke_objects.items()},
                        }, indent=2), encoding="utf-8")
                        return {"detail": completed, "result": result, "binding": binding, "rows": row_digests(after),
                            "objects": {**verified_objects, **smoke_objects}, "smoke_objects": smoke_objects,
                            "task_ids": [task["id"] for task in tasks],
                            "smoke_plan_id": job["output_payload"].get("plan_id"),
                            "smoke_run_id": job["output_payload"].get("run_result", {}).get("run_id")}
                    def row_digests(material):
                        return {table: {hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()
                            for row in rows} for table, rows in material.items()}

                    def native_digests(binding):
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            material = {}
                            for table in ("checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                                clause, values = ("", ()) if table == "checkpoint_migrations" else (
                                    " WHERE t.thread_id=%s", (binding.thread_id,))
                                cur.execute(f"SELECT to_jsonb(t) AS row FROM {settings.deep_agents.checkpoint_schema}.{table} t"
                                    + clause + " ORDER BY to_jsonb(t)::text", values)
                                material[table] = [row["row"] for row in cur.fetchall()]
                        return row_digests(material)

                    original = await execute_run(detail, http_status)
                    if regression:
                        assert original["result"]["status"] == "blocked"
                        original_native = native_digests(original["binding"])
                        created = await post("/runs/" + original["detail"]["run"]["id"] + "/regression",
                            {"result_ids": [original["result"]["id"]]}, 201)
                        assert created["run"]["run_kind"] == "regression"
                        assert created["run"]["execution_strategy"] == "agent"
                        assert created["run"]["parent_run_id"] == original["detail"]["run"]["id"]
                        assert created["run"]["id"] != original["detail"]["run"]["id"]
                        assert created["run"]["plan_snapshot"]["plan"]["id"] != original["detail"]["run"]["plan_snapshot"]["plan"]["id"]
                        regression_item, = created["items"]
                        assert regression_item["id"] != original["detail"]["items"][0]["id"]
                        assert regression_item["case_version_id"] == version_id
                        assert regression_item["regression_source_result_id"] == original["result"]["id"]
                        assert await get("/runs/" + original["detail"]["run"]["id"]) == original["detail"]
                        repeated = await execute_run(created, 200, generation=1)
                        assert repeated["result"]["status"] == "passed"
                        assert repeated["result"]["regression_source_result_id"] == original["result"]["id"]
                        assert repeated["result"]["id"] != original["result"]["id"]
                        assert repeated["result"]["attempt_id"] != original["result"]["attempt_id"]
                        assert repeated["binding"].binding_id != original["binding"].binding_id
                        assert repeated["binding"].session_id != original["binding"].session_id
                        assert repeated["binding"].turn_id != original["binding"].turn_id
                        assert len({original["binding"].fingerprint, repeated["binding"].fingerprint}) == 2
                        assert set(original["task_ids"]).isdisjoint(repeated["task_ids"])
                        assert set(original["objects"]).isdisjoint(repeated["objects"])
                        assert set(original["smoke_objects"]).isdisjoint(repeated["smoke_objects"])
                        assert original["smoke_plan_id"] == repeated["smoke_plan_id"] == plan.plan_id
                        assert original["smoke_run_id"] != repeated["smoke_run_id"]
                        assert await get("/runs/" + original["detail"]["run"]["id"]) == original["detail"]
                        assert all(original["rows"][table] <= repeated["rows"][table] for table in original["rows"])
                        assert native_digests(original["binding"]) == original_native
                        for uri, raw in original["objects"].items():
                            assert (await objects.read_object_uri(uri))["content"] == raw
                        assert len(planning_requests) == 1 and len(sends) == 5
                        assert effects == [{"path": "/health", "status": 500}, {"path": "/health", "status": 200}]
                        (tmp_path / "controlled-smoke-regression.json").write_text(json.dumps({
                            "original_run_id": original["detail"]["run"]["id"], "regression_run_id": repeated["detail"]["run"]["id"],
                            "case_version_id": version_id, "original_result": original["result"], "regression_result": repeated["result"],
                            "original_binding_id": original["binding"].binding_id, "regression_binding_id": repeated["binding"].binding_id,
                            "original_task_ids": original["task_ids"], "regression_task_ids": repeated["task_ids"],
                            "original_native_rows": {key: sorted(value) for key, value in original_native.items()},
                            "original_business_rows_preserved": True, "original_native_preserved": True,
                            "original_object_hashes": {uri: hashlib.sha256(raw).hexdigest() for uri, raw in original["objects"].items()},
                            "regression_object_hashes": {uri: hashlib.sha256(raw).hexdigest() for uri, raw in repeated["objects"].items()},
                            "http": effects, "model_requests": len(sends), "planning_requests": len(planning_requests),
                        }, indent=2), encoding="utf-8")
            finally:
                await queue.close()
                cleanup = Redis.from_url(settings.database.redis_url)
                try:
                    keys = [queue.stream, queue.stream + ":dead_letter"]
                    keys.extend(sorted(session_event_keys))
                    await cleanup.delete(*keys)
                finally:
                    await cleanup.aclose()


async def test_killed_smoke_approval_only_settles_original_assessment(tmp_path, current_source_release):
    await test_production_smoke_uses_formal_outbox_native_approval_and_worker_cli(
        tmp_path, current_source_release, "approved", 200, boundary="settlement_rollback")


async def test_smoke_failure_creates_and_executes_a_new_controlled_regression_run(tmp_path, current_source_release):
    await test_production_smoke_uses_formal_outbox_native_approval_and_worker_cli(
        tmp_path, current_source_release, "approved", 500, regression=True)
