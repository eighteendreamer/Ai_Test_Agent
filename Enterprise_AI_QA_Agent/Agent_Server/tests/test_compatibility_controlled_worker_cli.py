"""Formal compatibility APIs, cold Workers and Runner CLI share original facts.

Real isolated stores, official graph/SDK and native API Runner; local model and
HTTP target are synthetic. API observations do not prove a browser environment.
"""
from copy import deepcopy
import asyncio
import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
from langchain_core.messages import messages_to_dict
import pytest
from redis.asyncio import Redis

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.application.deep_agents.native_terminal import collect_native_terminal
from src.application.runtime.controlled_case_adapter import ControlledCaseGraphAdapter
from src.core.config import FrameworkMessageSubmissionPolicy
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.modes.compatibility_testing_mode.contracts import CompatibilityCase
from src.runtime.framework_event_completion import original_checkpoint_source
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.postgres_session_store import PostgresSessionStore
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.controlled_case_graph_input import parse_controlled_graph_input
from src.schemas.framework_model_call import FrameworkModelCallRecord
from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.settings import ModelConfigUpdateRequest
from tests.test_case_planning import finish, item
from tests.test_compatibility_api_execution import api_case, target
from tests.test_compatibility_frozen_plan import matrix_plan
from tests.test_compatibility_query_controlled_case import query_replies
from tests.test_compatibility_runner_controlled_case import read_journal
from tests.test_execution_worker_cli import child_environment, free_port, wait_api
from tests.test_framework_chat_models import _provider, _reply
from tests.test_framework_release_binding import current_source_release
from tests.test_smoke_execution_worker_cli import _smoke_runtime


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(any(os.getenv(key) != "1" for key in (
    "RUN_LIVE_EXECUTION_CLI_TESTS", "RUN_LIVE_RUSTFS_TESTS")),
    reason="requires owned production API/Workers/Runner CLI, isolated stores and scoped RustFS")]
TRANSPORT = "openai_chat_completions"


@pytest.mark.parametrize("response_status", [200, 503])
async def test_production_compatibility_uses_original_workers_runner_and_read_only_query(
        tmp_path, current_source_release, target, response_status, *, runner_boundary=None, worker_boundary=None):
    assert runner_boundary in {None, "mode_result", "artifact_upload", "report",
        "execution_running", "review_delivery", "running_query", "running_query_persistent",
        "server_mode_result", "server_execution_running"}
    assert worker_boundary in {None, "settlement_rollback"}
    assert worker_boundary is None or (runner_boundary is None and response_status == 503)
    query_during_running = runner_boundary in {"running_query", "running_query_persistent"}
    target_url, target_requests, target_status = target
    target_status[0] = response_status
    redis_url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL", "").strip()
    assert redis_url, "an explicit owned Redis is required"
    arguments, planning_requests, errors = {}, [], []
    respond_graph = []

    def respond(body):
        try:
            if not planning_requests:
                context = json.loads(next(row["content"] for row in body["messages"] if row["role"] == "user"))
                reply = _reply(TRANSPORT)
                reply["choices"][0]["message"]["content"] = json.dumps(finish(
                    item(context, "controlled-compatibility-api", key="target")))
                planning_requests.append(deepcopy(body))
                return reply
            return respond_graph[0](body)
        except Exception as exc:
            errors.append(type(exc).__name__)
            raise

    with _provider(TRANSPORT, response_factory=respond) as (model_url, sends):
        async with _smoke_runtime(tmp_path, redis_url, object_patterns=(
                "framework-models/*", "compatibility/reviewed-matrix/*")) as (
                settings, processes, run_queue, objects, _owned):
            release_store, release = current_source_release
            reference = tmp_path / "verified-release-reference.json"
            reference.write_text(release.model_dump_json(), encoding="utf-8")
            settings.orchestration.compatibility_runner_catalog_mode = "shared_local"
            settings.orchestration.agent_task_v2_stream = "qa:test:" + uuid4().hex + ":compat:v2"
            settings.orchestration.agent_task_v2_consumer_group = "compat-" + uuid4().hex[:12]
            settings.orchestration.turn_execution_lease_seconds = 20
            settings.orchestration.turn_execution_heartbeat_seconds = 2
            settings.orchestration.resource_default_lease_seconds = 20
            settings.deep_agents.enabled = settings.deep_agents.checkpoint_enabled = True
            settings.deep_agents.governed_tools_enabled = settings.deep_agents.controlled_case_execution_enabled = True
            settings.deep_agents.new_turns_enabled = True
            settings.deep_agents.pilot_mode_keys = ["compatibility_testing"]
            settings.deep_agents.controlled_case_submission_policy = FrameworkMessageSubmissionPolicy(
                checkpoint_namespace="controlled-compat-cli:v2", max_calls=8, max_tokens=500_000,
                deadline_seconds=900, graph_input_reservation_version=2)
            settings.deep_agents.release_store, settings.deep_agents.release_reference = release_store, reference
            processes.env = child_environment(settings)
            models = MySQLModelConfigStore(settings)
            models.initialize()
            model = models.upsert(ModelConfigUpdateRequest(model_name="controlled-compat-cli", provider="openai",
                transport=TRANSPORT, base_url=model_url, api_key=uuid4().hex, is_active=True,
                use_provider_defaults=False, capability_overrides=ModelCapabilitiesOverride(streaming=False),
                max_output_tokens=2048))
            port = free_port()
            api = processes.start("compatibility-api", "-m", "uvicorn", "src.main:app",
                "--host", "127.0.0.1", "--port", str(port))
            queue = RedisTaskQueue(settings.database.redis_url, stream=settings.orchestration.agent_task_v2_stream,
                group=settings.orchestration.agent_task_v2_consumer_group, socket_timeout_seconds=1)
            await queue.connect()
            session_events = None
            pids = [os.getpid(), api.pid]
            def start_worker(name, *, formal=True, persistent=False):
                extra = ("--release-store", str(release_store), "--release-reference", str(reference)) if formal else ()
                return processes.start(name, "-m",
                    "src.cli.run_agent_v2_worker" if formal else "src.cli.run_redis_worker",
                    *(("--worker-id", name) if persistent else ("--once", "--worker-id", name)), *extra)

            async def worker(name, *, formal=True):
                process = start_worker(name, formal=formal)
                assert await processes.wait(process, timeout=240) == 0
                pids.append(process.pid)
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
                    if query_during_running:
                        # The original main just created the ToolJob schema.
                        # A cold runtime verifies it through the existing
                        # maintenance/runtime split, never live CREATE INDEX.
                        settings.database.postgres_preinitialized_components = ["tool_jobs"]
                        await PostgresToolJobStore(settings).initialize()
                        processes.env = child_environment(settings)
                        (tmp_path / "running-query-schema-profile.json").write_text(json.dumps({
                            "maintenance_source": "original production main readiness",
                            "cold_worker_preinitialized_components": ["tool_jobs"],
                            "runtime_verifier": "PostgresToolJobStore.initialize",
                        }, indent=2), encoding="utf-8")
                    async def post(path, body, status=200):
                        response = await client.post(path, json=body)
                        assert response.status_code == status, (path, response.status_code, response.text, errors)
                        return response.json()
                    async def get(path):
                        response = await client.get(path)
                        assert response.status_code == 200, (path, response.status_code, response.text)
                        return response.json()
                    project = await post("/projects", {"project_key": "compat-cli-" + uuid4().hex[:12],
                        "name": "Controlled compatibility CLI", "base_url": target_url}, 201)
                    parent = await post("/sessions", {"project_id": project["id"], "mode_key": "compatibility_testing",
                        "preferred_model": model.key})
                    # Same server-owned precondition as recording_agent_production:
                    # public Session clients cannot grant private-target scope.
                    sessions = PostgresSessionStore(settings)
                    trusted_parent = await sessions.get_session(parent["id"])
                    trusted_parent.metadata.update(environment="testing", resource_scope={
                        "project_id": project["id"], "project_url": target_url})
                    await sessions.save_session(trusted_parent)
                    assert (await sessions.get_session(parent["id"])).metadata == trusted_parent.metadata
                    (tmp_path / "trusted-parent.json").write_text(json.dumps({
                        "session_id": parent["id"], "project_id": project["id"],
                        "authority_source": "server-owned loopback fixture; not public authorization",
                        "metadata": trusted_parent.metadata}, indent=2), encoding="utf-8")
                    plan = matrix_plan()
                    plan.product.entrypoint = target_url
                    plan.environments = plan.environments[:1]
                    plan.cases = [CompatibilityCase.model_validate(api_case(target_url))]
                    fixed_content = {"objective": "Run only the reviewed API matrix; do not invent environment proof",
                        "compatibility_plan": plan.model_dump(mode="json")}
                    arguments.update(action="execute_approved_plan", plan=plan.model_dump(mode="json"),
                        _case_action={"item_key": "target"})
                    reply, graph_requests, query = query_replies(TRANSPORT, arguments,
                        "pending" if query_during_running else "reported",
                        api_response_status=None if query_during_running else response_status)
                    respond_graph[:] = [reply]
                    case = await post(f"/projects/{project['id']}/test-cases", {"case_key": "controlled-compatibility-api",
                        "title": "Reviewed API matrix", "mode_key": "compatibility_testing", "case_type": "json",
                        "content_json": fixed_content, "execution_notes": "Keep exact native API input and assertions.",
                        "source_refs": [{"source_type": "manual", "source_id": "controlled-compatibility-cli"}],
                        "model_key": "manual", "prompt_version": "manual-v1", "skill_versions": {"manual": "v1"}}, 201)
                    case_id, version_id = case["case"]["id"], case["version"]["id"]
                    await post(f"/test-cases/{case_id}/submit-review", {})
                    await post(f"/test-cases/{case_id}/activate", {})
                    policy = await client.put(f"/projects/{project['id']}/case-plans/policy",
                        json={"action_binding_protocol": "case-action-binding-v1"})
                    assert policy.status_code == 200, policy.text
                    planned = await post(f"/projects/{project['id']}/case-plans", {
                        "objective": fixed_content["objective"], "model_key": model.key, "candidate_case_ids": [case_id]}, 201)
                    detail = await post(f"/projects/{project['id']}/case-plans/{planned['id']}/runs", {
                        "creation_key": "controlled-compat-cli", "mode_key": "compatibility_testing",
                        "session_id": parent["id"]}, 201)
                    run_id, selected = detail["run"]["id"], detail["items"][0]
                    assert selected["case_version_id"] == version_id and len(planning_requests) == 1
                    assert await PostgresTaskOutbox(settings).relay_once(run_queue, limit=1) == 1
                    await worker("compat-run-initial", formal=False)
                    with postgres_connect(settings) as connection, connection.cursor() as cursor:
                        cursor.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE run_item_id=%s",
                            (selected["id"],))
                        initial, = [dict(row) for row in cursor.fetchall()]
                    binding = RuntimeBinding.model_validate(initial["runtime_binding"])
                    assert binding.release_reference == release and initial["status"] == "queued" and initial["attempt_no"] == 0
                    session_events = "qa:session:" + binding.session_id + ":events"
                    assert target_requests == [] and graph_requests == []
                    for generation in (0, 1):
                        assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
                        await worker("compat-v2-" + str(generation))
                        waiting = await get("/runs/" + run_id)
                        selected, = waiting["items"]
                        assert selected["status"] == "waiting_approval" and waiting["results"] == []
                        assert len(graph_requests) == generation + 1 and target_requests == []
                        if generation == 0:
                            first_approval = selected["approval_id"]
                        else:
                            assert selected["approval_id"] != first_approval
                        await post(f"/run-items/{selected['id']}/approval", {
                            "approval_id": selected["approval_id"], "decision": "approved"}, 202)
                        await drained(queue)
                    tasks = await get("/compatibility/tasks")
                    assert len(tasks) == 1 and tasks[0]["status"] == "queued"
                    catalog = Path(settings.data_dir) / "compatibility/runner_state.json"
                    assert json.loads(catalog.read_text())["tasks"] == tasks
                    journal = tmp_path / "runner-state.sqlite3"
                    recovery = None
                    async def restart_api(*, stopped=False):
                        nonlocal api
                        killed = api
                        if not stopped:
                            killed.kill()
                            assert await processes.wait(killed, timeout=15) != 0
                        assert killed.poll() is not None and killed.returncode != 0
                        api = processes.start("compatibility-api-restarted", "-m", "uvicorn", "src.main:app",
                            "--host", "127.0.0.1", "--port", str(port))
                        pids.append(api.pid)
                        await wait_api(client, api)
                        return {"killed_pid": killed.pid, "killed_returncode": killed.returncode,
                            "restarted_pid": api.pid, "original_address_preserved": True}
                    if runner_boundary in {"execution_running", "review_delivery", "running_query",
                            "running_query_persistent",
                            "server_execution_running"}:
                        from tests.compatibility_running_runner_cli import preserve_running_runner_review

                        before_unknown = await get("/runs/" + run_id)
                        async def settle_running_query():
                            original_catalog = catalog.read_bytes()
                            assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
                            persistent_evidence = None
                            if runner_boundary == "running_query_persistent":
                                from tests.compatibility_persistent_worker_cli import persistent_query

                                persistent_evidence = await persistent_query(settings=settings, processes=processes,
                                    start_worker=start_worker, queue=queue, get=get, run_id=run_id,
                                    run_item_id=selected["id"], pids=pids)
                            else:
                                await worker("compat-v2-query-running")
                            settled = await get("/runs/" + run_id)
                            result, = settled["results"]
                            assert settled["run"]["status"] == "completed" and result["status"] == "blocked"
                            assert result["case_version_id"] == version_id and result["verification_ids"]
                            assert len(graph_requests) == 3 and len(sends) == 4 and errors == []
                            assert target_requests == ["/reviewed"] and catalog.read_bytes() == original_catalog
                            await drained(queue)
                            with postgres_connect(settings) as connection, connection.cursor() as cursor:
                                cursor.execute("SET TRANSACTION READ ONLY")
                                cursor.execute(f"SELECT to_jsonb(t) AS row FROM {settings.database.postgres_tool_job_table} t "
                                    "WHERE input_payload->>'action'='get_dispatch_result'")
                                original_query, = [row["row"] for row in cursor.fetchall()]
                            output = original_query["output_payload"]
                            assert original_query["status"] == "partial" and output["phase"] == "running"
                            assert output["execution_authority"] is output["runner_terminal"] is False
                            assert output["adjudication_status"] == "not_assessed"
                            observed, = output["api_observations"]
                            assert observed["status"] == "not_run" and observed["reason"] == "mode_result_unbound"
                            assert observed["assertion_count"] == observed["passed_count"] == observed["failed_count"] == 0
                            assert observed["checks"] == [] and "tool_job_id" not in observed
                            assert output["matrix_adjudication"]["status"] == "not_run"
                            assert output["matrix_adjudication"]["assertion_count"] == 0
                            return {"run": settled, "query_job": original_query,
                                "target_requests": list(target_requests), "graph_requests": len(graph_requests),
                                "model_requests": len(sends), "original_catalog_unchanged": True,
                                "persistent_worker": persistent_evidence}
                        if runner_boundary == "server_execution_running":
                            from tests.compatibility_server_running_cli import kill_running_server
                            review = await kill_running_server(processes=processes, settings=settings,
                                origin=f"http://127.0.0.1:{port}", journal=journal, catalog=catalog,
                                tmp_path=tmp_path, target_requests=target_requests, pids=pids,
                                api=api, restart_server=restart_api)
                        else:
                            review = await preserve_running_runner_review(processes=processes, settings=settings,
                                origin=f"http://127.0.0.1:{port}", journal=journal, catalog=catalog,
                                tmp_path=tmp_path, target_requests=target_requests, pids=pids,
                                deliver_review=runner_boundary in {"review_delivery", "running_query", "running_query_persistent"},
                                while_running=settle_running_query if query_during_running else None)
                        if query_during_running:
                            assert await get("/runs/" + run_id) == review["concurrent_query"]["run"]
                        else:
                            assert await get("/runs/" + run_id) == before_unknown
                            assert before_unknown["results"] == [] and len(graph_requests) == 2 and len(sends) == 3
                        assert target_requests == ["/reviewed"] and errors == []
                        if runner_boundary in {"execution_running", "server_execution_running"}:
                            with postgres_connect(settings) as connection, connection.cursor() as cursor:
                                cursor.execute("SET TRANSACTION READ ONLY")
                                cursor.execute(f"SELECT operation,status,attempt_no FROM "
                                    f"{settings.database.postgres_agent_task_table} WHERE run_item_id=%s ORDER BY sequence",
                                    (selected["id"],))
                                pending_tasks = [dict(row) for row in cursor.fetchall()]
                                cursor.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call "
                                    "ORDER BY attempt_id")
                                pending_ledger = [FrameworkModelCallRecord.model_validate(row["record"]) for row in cursor.fetchall()]
                            assert pending_tasks == [
                                {"operation": "case_execute", "status": "completed", "attempt_no": 1},
                                {"operation": "case_approval", "status": "completed", "attempt_no": 1},
                                {"operation": "case_approval", "status": "queued", "attempt_no": 0}]
                            assert len(pending_ledger) == 2 and all(call.phase == "completed" for call in pending_ledger)
                            pending_objects = {}
                            for call in pending_ledger:
                                wire, = call.wire_observations
                                for ref in [call.request, *[value.response for value in call.response_observations],
                                        wire.request, wire.response]:
                                    raw = (await objects.read_object_uri(ref.storage_uri))["content"]
                                    assert len(raw) == ref.size_bytes and hashlib.sha256(raw).hexdigest() == ref.sha256
                                    pending_objects[ref.storage_uri] = ref.sha256
                            assert len(pending_objects) == 8
                            assert len(set(pids)) == len(pids) == (
                                10 if runner_boundary == "server_execution_running" else 9)
                            evidence_name = ("compatibility-server-pending-review.json"
                                if runner_boundary == "server_execution_running" else "compatibility-pending-review.json")
                            (tmp_path / evidence_name).write_text(json.dumps({
                                "scope": "production main and cold Runner; running native result remains review",
                                "run": before_unknown, "tasks": pending_tasks, "runner_review": review, "pids": pids,
                                "model_requests": len(sends), "graph_requests": len(graph_requests),
                                "target_requests": target_requests, "model_objects": pending_objects,
                            }, indent=2), encoding="utf-8")
                            return
                        recovery = review
                    elif runner_boundary is not None:
                        from tests.compatibility_runner_fault_relay import kill_and_recover_runner

                        recovery = await kill_and_recover_runner(processes=processes, settings=settings,
                            origin=f"http://127.0.0.1:{port}",
                            boundary="mode_result" if runner_boundary == "server_mode_result" else runner_boundary,
                            journal=journal, catalog=catalog, tmp_path=tmp_path,
                            target_requests=target_requests, pids=pids,
                            restart_server=restart_api if runner_boundary == "server_mode_result" else None)
                    else:
                        runner = processes.start("compat-runner", "-m", "src.application.compatibility.runner_client",
                            "--base-url", f"http://127.0.0.1:{port}", "--runner-id", "compatibility-cli",
                            "--capabilities", "local_browser,chrome", "--max-parallel", "1",
                            "--executor", "server-mode-calls", "--state-file", str(journal), "--once")
                        assert await processes.wait(runner, timeout=180) == 0
                        pids.append(runner.pid)
                    assert target_requests == ["/reviewed"]
                    assert read_journal(journal)["entries"] == [] and read_journal(journal)["pending_poll"] == []
                    runner_tasks = await get("/compatibility/tasks")
                    assert len(runner_tasks) == 1
                    # The native request completed in both windows; delivery
                    # status must not replace its independently tested verdict.
                    assert runner_tasks[0]["status"] == "completed"
                    delivered, = runner_tasks[0]["result"]["mode_call_results"]
                    assert delivered["status"] == "completed"
                    assert delivered["output"]["ok"] is (response_status == 200)
                    actual_api = delivered["output"]["task_result"]
                    assert actual_api["status"] == ("completed" if response_status == 200 else "failed")
                    assert actual_api["response_status"] == response_status
                    assert [row["passed"] for row in actual_api["check_results"]] == [response_status == 200] * 2
                    runner_objects = {}
                    artifact, = runner_tasks[0]["artifacts"]
                    assert artifact["type"] == "runner_log" and artifact["uri"].startswith(
                        f"rustfs://{settings.storage.rustfs_bucket}/compatibility/{plan.plan_id}/")
                    original_log = (await objects.read_object_uri(artifact["uri"]))["content"]
                    public_log = await client.get("/compatibility/artifacts/" + artifact["artifact_id"] + "/content")
                    assert public_log.status_code == 200 and public_log.content == original_log
                    assert len(original_log) == artifact["metadata"]["size_bytes"]
                    recorded_log = json.loads(original_log)
                    assert recorded_log["result"]["mode_call_results"] == runner_tasks[0]["result"]["mode_call_results"]
                    runner_objects[artifact["uri"]] = original_log
                    before_query = catalog.read_bytes()
                    worker_recovery = None
                    if not query_during_running:
                        assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
                        if worker_boundary == "settlement_rollback":
                            from tests.compatibility_worker_settlement_cli import kill_query_before_settlement

                            def observations():
                                return {"model_requests": len(sends), "graph_requests": len(graph_requests),
                                    "target_requests": list(target_requests),
                                    "catalog_sha256": hashlib.sha256(catalog.read_bytes()).hexdigest(),
                                    "runner_journal": read_journal(journal)}

                            worker_recovery = await kill_query_before_settlement(
                                settings=settings, processes=processes, binding=binding, run_item_id=selected["id"],
                                run_id=run_id, start_worker=start_worker, worker=worker, queue=queue, get=get,
                                observations=observations, tmp_path=tmp_path, pids=pids)
                        else:
                            await worker("compat-v2-query")
                    completed = await get("/runs/" + run_id)
                    result, = completed["results"]
                    assert completed["run"]["status"] == "completed"
                    assert result["status"] == ("blocked" if query_during_running or response_status == 200 else "failed")
                    assert result["case_version_id"] == version_id and result["verification_ids"]
                    assert catalog.read_bytes() == before_query and target_requests == ["/reviewed"]
                    assert len(graph_requests) == 3 and len(sends) == 4 and errors == []
                    await drained(queue)
                    await worker("compat-run-deferred", formal=False)
                    await drained(run_queue)

                    def originals():
                        tables = [settings.database.postgres_session_table, settings.database.postgres_message_table,
                            settings.database.postgres_snapshot_table, settings.database.postgres_event_table,
                            settings.database.postgres_approval_table, settings.database.postgres_tool_job_table,
                            settings.database.postgres_tool_artifact_table, settings.database.postgres_test_run_table,
                            settings.database.postgres_test_run_item_table, settings.database.postgres_test_run_attempt_table,
                            settings.database.postgres_test_case_result_table, settings.database.postgres_agent_task_table,
                            settings.database.postgres_agent_attempt_table, settings.database.postgres_agent_task_table + "_runtime",
                            settings.database.postgres_agent_task_table + "_model_call"]
                        with postgres_connect(settings) as connection, connection.cursor() as cursor:
                            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                            material = {}
                            for table in tables:
                                cursor.execute(f"SELECT to_jsonb(t) AS row FROM {table} t ORDER BY to_jsonb(t)::text")
                                material[table] = [row["row"] for row in cursor.fetchall()]
                            return material
                    material = originals()
                    tasks = sorted(material[settings.database.postgres_agent_task_table], key=lambda row: row["sequence"])
                    assert [task["operation"] for task in tasks] == [
                        "case_execute", "case_approval", "case_approval", *(["case_settle"] if worker_recovery else [])]
                    lost_task_id = worker_recovery["origin_task_id"] if worker_recovery else None
                    assert all(task["status"] == ("recovery_required" if task["id"] == lost_task_id else "completed")
                        and task["attempt_no"] == 1 for task in tasks)
                    attempt, = material[settings.database.postgres_test_run_attempt_table]
                    checkpoint = attempt["record"]["checkpoint_payload"]
                    asset = checkpoint["runtime_result_asset"]
                    jobs = material[settings.database.postgres_tool_job_table]
                    native_job, = [job for job in jobs if job["tool_key"] == "api-test-runner"]
                    assert native_job["status"] == "completed"
                    assert native_job["output_payload"]["task_result"] == actual_api
                    query_job, = [job for job in jobs if job["input_payload"].get("action") == "get_dispatch_result"]
                    if query_during_running:
                        assert query_job == recovery["concurrent_query"]["query_job"]
                        assert completed == recovery["concurrent_query"]["run"]
                    matrix = query_job["output_payload"]["matrix_adjudication"]
                    assert matrix["adjudication_status"] == "not_assessed"
                    assert asset["verification_results"][1]["metadata"]["matrix_adjudication"] == matrix
                    assert checkpoint["assessment"]["completion"]["status"] == result["status"]
                    if worker_recovery:
                        from tests.compatibility_worker_settlement_cli import terminal_material, producer_identity

                        receipt = tasks[-1]["result_payload"]["case_recovery_settlement_receipt"]
                        assert receipt["scope"] == "controlled_case_recovery_settlement_only"
                        assert receipt["origin_task_id"] == lost_task_id and receipt["result_id"] == result["id"]
                        assert receipt["assessment_sha256"] == checkpoint["assessment"]["asset_sha256"]
                        assert terminal_material(settings, selected["id"]) == worker_recovery["originals"]
                        assert producer_identity(settings, binding, lost_task_id) == worker_recovery["producer_identity"]
                    source_task, = [task for task in tasks if task["id"] == asset["task_id"]]
                    with postgres_connect(settings) as connection, connection.cursor() as cursor:
                        source = original_checkpoint_source(cursor, settings, binding, source_task, asset["owner_epoch"])
                    provider = DeepAgentCheckpointProvider(settings)
                    def forbidden(*args, **kwargs):
                        pytest.fail("Native terminal read reached an executable model or policy")
                    adapter = ControlledCaseGraphAdapter(model_resolver=forbidden, checkpointer_factory=provider.open,
                        model_call_policy=None)
                    try:
                        original_input = parse_controlled_graph_input(initial["input_payload"]["case_execution_input"]["graph_input"])
                        async with adapter.open_native_reader(original_input, source=source) as (graph, reader):
                            native = await collect_native_terminal(graph, reader, {"configurable": {"thread_id": binding.thread_id}})
                        messages = messages_to_dict(native.values["messages"])
                        assert [row["type"] for row in messages] == ["human", "ai", "tool", "ai", "tool", "ai"]
                        assert messages == asset["runtime_result"]["state"]["framework_messages"]
                        assert messages == asset["runtime_result"]["snapshot"]["graph_state"]["framework_messages"]
                        assert messages[:1] == original_input.framework_messages
                    finally:
                        await provider.close()
                    retained = {}
                    ledger = material[settings.database.postgres_agent_task_table + "_model_call"]
                    assert len(ledger) == 3
                    for row in ledger:
                        call = FrameworkModelCallRecord.model_validate(row["record"])
                        assert call.phase == "completed"
                        wire, = call.wire_observations
                        for ref in [call.request, *[value.response for value in call.response_observations],
                                wire.request, wire.response]:
                            raw = (await objects.read_object_uri(ref.storage_uri))["content"]
                            assert len(raw) == ref.size_bytes and hashlib.sha256(raw).hexdigest() == ref.sha256
                            retained[ref.storage_uri] = raw
                    assert len(retained) == 12
                    before = hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()
                    for index, task in enumerate(tasks):
                        with postgres_connect(settings) as connection, connection.cursor() as cursor:
                            cursor.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} "
                                "WHERE stream=%s AND payload->>'task_id'=%s", (queue.stream, task["id"]))
                            delivery, = [row["payload"] for row in cursor.fetchall()]
                        await queue.enqueue(delivery)
                        await worker("compat-terminal-replay-" + str(index))
                        await drained(queue)
                    assert hashlib.sha256(json.dumps(originals(), sort_keys=True).encode()).hexdigest() == before
                    assert await get("/runs/" + run_id) == completed and catalog.read_bytes() == before_query
                    assert len(graph_requests) == 3 and target_requests == ["/reviewed"]
                    assert len(set(pids)) == len(pids)
                    for uri, raw in {**retained, **runner_objects}.items():
                        assert (await objects.read_object_uri(uri))["content"] == raw
                    (tmp_path / "compatibility-production-cli.json").write_text(json.dumps({
                        "scope": "production main + Run/v2/Runner CLI; synthetic loopback model/API",
                        "response_status": response_status, "result": result, "matrix": matrix,
                        "pids": pids, "requests": target_requests, "native_messages": messages,
                        "native_proof": native.proof.model_dump(mode="json"),
                        "original_rows_sha256": before, "replay_additional_calls": 0,
                        "runner_tasks": runner_tasks, "query": query, "model_requests": len(sends),
                        "model_objects": {uri: hashlib.sha256(raw).hexdigest() for uri, raw in retained.items()},
                        "runner_objects": {uri: hashlib.sha256(raw).hexdigest() for uri, raw in runner_objects.items()},
                        "runner_recovery": recovery,
                        "worker_recovery": worker_recovery,
                    }, indent=2), encoding="utf-8")
            finally:
                await processes.close()
                await queue.close()
                redis = Redis.from_url(settings.database.redis_url)
                try:
                    await redis.delete(queue.stream, queue.stream + ":dead_letter", *([session_events] if session_events else []))
                finally:
                    await redis.aclose()
