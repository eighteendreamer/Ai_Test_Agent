"""Hard-kill original Redis approval Workers around the real SDK load.

Planning and supplier replies are controlled; workers/graph/SDK/PG/Redis/
RustFS and the domain Runner are real. No production registration is granted.
"""
import asyncio
from contextlib import AsyncExitStack
from copy import deepcopy
import json
import hashlib
from threading import Event
from types import SimpleNamespace

import pytest
from langchain_core.messages import messages_to_dict

from src.application.deep_agents.framework_transcript import deserialize_messages
from src.application.models.framework_model_call_policy import canonical_model_input
from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.application.runtime.controlled_case_executor import ControlledCaseExecutor
from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
from src.runtime.controlled_case_approval_repark import ControlledCaseApprovalReparks
from src.runtime.controlled_case_assessment import ControlledCaseAssessments
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.schemas.session import ApprovalDecisionRequest
from src.schemas.framework_approval import approval_value_hash
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness, reviewed_case, workload
from tests.test_ai_stream_controlled_case import formal_source, provider_replies, prepare_ai_input, live
from tests.test_ai_stream_case_worker import facts
from tests.test_ai_stream_load import evidence_scope
from tests.test_ai_stream_load_tool import KEY, tool_scope, load_artifact
from tests.test_controlled_case_executor import execution
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_approval_dispatch import dispatch_caps, worker
from tests.test_execution_worker_cli import Processes, child_environment
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider
from tests.test_controlled_case_pending_approvals import native_originals


def related_originals_sha256(s, h):
    tables = (h.settings.database.postgres_tool_artifact_table, h.settings.database.postgres_approval_table,
        h.settings.database.postgres_task_outbox_table, s.h.tasks._tasks + "_decision")
    material = {}
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        for table in tables:
            cur.execute(f"SELECT to_jsonb(t) AS row FROM {table} t ORDER BY to_jsonb(t)::text")
            material[table] = [row["row"] for row in cur.fetchall()]
    return approval_value_hash(material)


async def formal_attempt_original(s):
    detail = await s.d.runs.get_execution_detail(s.item.run_id, s.item.id, s.attempt.id)
    return next(row for row in detail.attempts if row.id == s.attempt.id).model_dump(mode="json")


async def process_facts(s, h, task_id):
    return approval_value_hash({"original": await facts(s, h, task_id), "material": related_originals_sha256(s, h),
        "formal_attempt": await formal_attempt_original(s)})


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [False, True])
async def test_borrowed_ai_tables_survive_return_or_fixture_failure(harness, failure):
    from tests.test_framework_model_policy import governed
    from tests.test_ai_stream_load import freeze
    from tests.test_ai_stream_load_tool import prepare

    class FixtureFailure(RuntimeError):
        pass

    with _provider("openai_chat_completions") as (url, sends):
        async with governed(harness, _config("openai_chat_completions", url)) as h, evidence_scope(h), tool_scope(h):
            await prepare(h, freeze(h))
            original = await h.jobs.get_job(h.proposal.job.id)
            tables = (h.settings.database.postgres_tool_job_table, h.settings.database.postgres_tool_artifact_table)
            borrowed = SimpleNamespace(**vars(h))
            try:
                async with tool_scope(borrowed, runtime_port=True, model_key=h.request.model_key, table_names=tables):
                    assert await borrowed.jobs.get_job(original.id) == original
                    if failure:
                        raise FixtureFailure("Borrowed AI fixture failure")
            except FixtureFailure:
                assert failure
            assert await h.jobs.get_job(original.id) == original
            assert sends == []


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("window", ["inflight", "after_load_return", "before_redis_ack"])
async def test_killed_sdk_worker_preserves_unknown_or_reads_one_committed_result(
        formal_harness, tmp_path, transport, window, recovery_probe=False):
    entered, release = Event(), Event()
    arguments, receipt, target, loads = {}, {"schema_version": 1, "steps": []}, [], []
    disconnected = []

    def write_body(handler, raw):
        if window == "inflight" and loads:
            entered.set()
            assert release.wait(150), "Parent did not finish the in-flight hard-kill window"
        try:
            handler.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError) as exc:
            # Expected only after the parent killed the owning process; retain
            # the transport result rather than leak a server-thread traceback.
            disconnected.append(type(exc).__name__)

    with _provider(transport, response_factory=lambda body: target[0](body), write_body=write_body) as (url, sends):
        configuration = _config(transport, url)
        frozen = workload(formal_harness, configuration)
        arguments.update(ai_stream_load_ref={"schema_version": 1, "workload_id": str(frozen.workload_id),
            "plan_sha256": frozen.fingerprint}, _case_action={"item_key": "target"})
        respond, graph_calls, loads = provider_replies(transport, arguments, receipt)
        target.append(respond)
        try:
            async with reviewed_case(formal_harness, tmp_path, frozen, activate_newer=True) as formal:
                async with formal_source(formal_harness, formal, configuration) as s:
                    async def prepare_input(models):
                        return await prepare_ai_input(s, tmp_path, models)
                    async with execution(s, configuration, prepare_input=prepare_input, claim_task=False) as h, evidence_scope(h), tool_scope(
                            h, runtime_port=True, model_key=configuration.key), AsyncExitStack() as teardown:
                        h.tool_registry.get(KEY).input_schema = deepcopy(s.asset.runtime_preparation.initial_state[
                            "context_bundle"]["framework_tool_descriptors"][0]["input_schema"])
                        from tests.test_ai_stream_controlled_case import ai_load_caps
                        caps = ai_load_caps(dispatch_caps())
                        waits = ControlledCaseApprovalWaits(s.h.tasks, projection=h.projector)
                        submissions = ControlledCaseApprovalSubmission(waits)
                        continuations = ControlledCaseApprovalContinuations(submissions)
                        executor = ControlledCaseExecutor(task_store=s.h.tasks, graph_adapter=h.adapter,
                            approval_continuations=continuations, framework_capabilities=caps)
                        runtime = ControlledCaseRuntime(runtime_service=h.runtime, session_service=s.h.sessions,
                            assessment_service=ControlledCaseAssessments(s.h.tasks),
                            settlement_service=ControlledCaseSettlements(s.h.tasks), executor=executor,
                            approval_wait_service=waits, approval_repark_service=ControlledCaseApprovalReparks(continuations))
                        dispatcher = AgentTaskDispatcher(h.settings, s.h.tasks, s.h.sessions, s.h.resources,
                            framework_capabilities=caps, controlled_case_runtime=runtime,
                            controlled_case_approval_submission=submissions)
                        queue = RedisTaskQueue(h.settings.database.redis_url,
                            stream=h.settings.orchestration.agent_task_v2_stream, group="scoped-settlement", client=s.h.redis)
                        await queue.connect()
                        p = SimpleNamespace(s=s, h=h)
                        assert await s.h.outbox.relay_once(queue) == 1
                        assert await worker(p, queue, dispatcher, name="ai-process-initial").run_once() == 1
                        root = await s.h.tasks.get(h.task.id)
                        waited = await waits.read_state_for_task(h.task.id, capabilities=caps)
                        job, = await h.jobs.list_jobs(session_id=s.session.id)
                        receipt["steps"] = [{"item_key": "target", "status": "passed",
                            "summary": "Finite samples only; AI SLA not configured.", "outputs": {},
                            "checks": [{"name": "finite reviewed samples", "expected_path_tokens": ["expected_completed_samples"],
                                "operator": "equals", "observations": [{"call_id": job.call_id,
                                    "output_path_tokens": ["metrics", "ai_stream", "sample_count"]}]}]}]
                        accepted = await dispatcher.submit_case_approval(s.item.id, waited.state["tool_results"][0]["approval_id"],
                            ApprovalDecisionRequest(decision="approved"))
                        raw = wire(p, accepted.task.id)
                        assert await s.h.outbox.relay_once(queue) == 1
                        assert len(graph_calls) == 1 and loads == []
                        settings = h.settings.model_copy(deep=True)
                        settings.orchestration.resource_default_lease_seconds = 2
                        s.h.resources._cleanup_stream = s.h.prefix + ":cleanup"
                        processes = Processes(tmp_path, settings)
                        teardown.push_async_callback(processes.close)
                        teardown.callback(release.set)
                        gate = s.h.prefix + ":ai-process"

                        def start(mode, *, recovery=False):
                            processes.env = child_environment(settings)
                            processes.env.update(QA_AI_WORKER_MODEL=json.dumps(configuration.model_dump(mode="json"))
                                if mode != "read" else "null", QA_AI_WORKER_PREFIX=s.h.prefix,
                                QA_AI_WORKER_DELIVERY=json.dumps(raw), QA_AI_WORKER_GATE=gate + ":" + mode,
                                QA_AI_WORKER_MODE=mode, QA_FRAMEWORK_WORKER_DIAGNOSTICS="1",
                                QA_AI_KILL_AFTER_LOAD_RETURN="1" if window == "after_load_return" and not recovery else "0",
                                QA_AI_RECOVERY_PROBE="1" if recovery else "0")
                            return processes.start("ai-" + mode + "-" + str(len(processes.children)),
                                "-m", "tests.ai_stream_case_process_ports")

                        mode = "before_redis_ack" if window == "before_redis_ack" else "finish"
                        producer = start(mode)
                        reached = None
                        async with asyncio.timeout(140):
                            while not (entered.is_set() if window == "inflight" else reached):
                                reached = await s.h.redis.blpop(gate + ":" + mode, timeout=1)
                                assert producer.poll() is None, "Original Worker exited; see its preserved stdout/stderr"
                        if window != "inflight":
                            assert reached[1] == mode
                        producer.kill()
                        assert await processes.wait(producer, timeout=10) != 0
                        release.set()
                        committed = window == "before_redis_ack"
                        expected_calls = 5 if committed else 2 if window == "inflight" else 4
                        expected_loads = 1 if window == "inflight" else 3
                        expected_tokens = 10 if window == "inflight" else expected_calls * 10
                        current = await s.h.tasks.get(accepted.task.id)
                        saved_job = await h.jobs.get_job(job.id)
                        ledger = await s.calls.snapshot(s.binding)
                        saved = await s.d.runs.get_run(s.item.run_id)
                        assert current.status == ("completed" if committed else "running")
                        assert current.attempt_no == 1 and current.result_payload is None
                        assert current.result_status == ("completed" if committed else None)
                        assert saved_job.status.value == ("completed" if committed else "running")
                        assert len(graph_calls) == (2 if committed else 1)
                        assert len(loads) == expected_loads
                        assert ledger.reserved_calls == len(sends) == expected_calls
                        assert ledger.actual_tokens == expected_tokens
                        assert [call.phase for call in ledger.calls].count("invoking") == int(window == "inflight")
                        assert [call.phase for call in ledger.calls].count("completed") == expected_calls - int(window == "inflight")
                        assert ledger.unknown_calls == 0
                        assert len(saved.results) == int(committed)
                        assert (await s.h.redis.xpending(queue.stream, queue.group))["pending"] == 1
                        assert await s.h.tasks.get(h.task.id) == root
                        if committed:
                            assert saved.results[0].status == "passed" and saved.results[0].attempt_id == s.attempt.id
                            detail = await s.d.runs.get_execution_detail(s.item.run_id, s.item.id, s.attempt.id)
                            attempt = next(row for row in detail.attempts if row.id == s.attempt.id)
                            assert attempt.checkpoint_version == 13
                            settlement = attempt.checkpoint_payload["settlement"]
                            assert settlement["task_id"] == accepted.task.id and settlement["attempt_id"] == current.attempt_id
                            assert settlement["result_id"] == saved.results[0].id
                            snapshot, = await s.h.store.list_snapshots(s.session.id)
                            result_state = attempt.checkpoint_payload["runtime_result_asset"]["runtime_result"]["state"]
                            assert snapshot.graph_state["framework_messages"] == result_state["framework_messages"]
                            native = deserialize_messages(snapshot.graph_state["framework_messages"])
                            assert [message.type for message in native] == ["human", "ai", "tool", "ai"]
                            assert messages_to_dict(native[:1]) == s.asset.graph_input.framework_messages
                            source = saved_job.output_payload["ai_stream_load"]["case_source"]
                            assert source["case_version_id"] == formal.version.id != formal.newer.id
                            artifact = load_artifact(saved_job.output_payload)
                            original = await h.policy._evidence._objects.read_object_uri(artifact["path"])
                            (tmp_path / "process-load-original.json").write_bytes(original["content"])
                        else:
                            assert saved_job.output_payload == {} and saved_job.metadata.get("tool_output_observation") is None
                            assert saved_job.input_payload == arguments
                            assert (await s.d.runs.get_item(s.item.id)).result_id is None
                        if window == "inflight":
                            call, = [row for row in ledger.calls if row.phase == "invoking"]
                            assert call.started_at is not None and call.settled_at is None
                            assert call.settled_response_id is None and call.response_observations == [] and call.usage is None
                            assert call.owner_task_id == accepted.task.id and call.owner_attempt_id == current.attempt_id
                            logical = hashlib.sha256(canonical_model_input([
                                "dto-position-v1", s.binding.binding_id, f"ai-stream:{frozen.workload_id}:0:0"])).hexdigest()
                            assert call.intent.logical_call_id == logical
                            assert call.request is not None
                            request = await h.policy._evidence.read(call.request)
                            (tmp_path / "inflight-original-request.json").write_text(json.dumps(request, indent=2), encoding="utf-8")
                            assert ledger.charged_tokens == 10 + call.intent.reserved_tokens
                        else:
                            assert ledger.charged_tokens == expected_tokens
                        async with asyncio.timeout(8):
                            while await s.h.resources.list_active():
                                await asyncio.sleep(.1)
                        await s.h.resources.reap_expired()
                        assert await s.h.resources.usage_snapshot() == {}
                        baseline = await process_facts(s, h, accepted.task.id)
                        reader = start("read")
                        assert await processes.wait(reader, timeout=120) == 0, "Reader failed; see preserved stdout/stderr"
                        result = await s.h.redis.blpop(gate + ":read", timeout=1)
                        assert result is not None and json.loads(result[1])["processed"] == int(committed)
                        assert await process_facts(s, h, accepted.task.id) == baseline
                        assert len(sends) == expected_calls
                        assert (await s.h.redis.xpending(queue.stream, queue.group))["pending"] == int(not committed)
                        assert await s.h.redis.xlen(queue.stream + ":dead_letter") == 0
                        assert await s.h.resources.list_active() == []
                        if recovery_probe:
                            assert not committed
                            # Observe the original DB clock deadlines. Never
                            # fabricate expiry or increase a lease to pass.
                            async with asyncio.timeout(settings.orchestration.turn_execution_lease_seconds + 30):
                                while True:
                                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                                        cur.execute(f"SELECT NOT ((s.metadata->>'turn_lease_expires_at')::timestamptz > clock_timestamp() "
                                            "AND r.expires_at > clock_timestamp() AND i.lease_expires_at > clock_timestamp()) AS expired "
                                            f"FROM {settings.database.postgres_session_table} s, {s.h.tasks._tasks}_runtime r, "
                                            f"{s.d.runs._item_table} i WHERE s.id=%s AND r.binding_id=%s AND i.id=%s",
                                            (s.session.id, s.binding.binding_id, s.item.id))
                                        expired = cur.fetchone()["expired"]
                                    if expired is True:
                                        break
                                    await asyncio.sleep(.25)
                            protected = ((await s.d.runs.get_run(s.item.run_id)).model_dump(mode="json"),
                                (await h.jobs.get_job(job.id)).model_dump(mode="json"),
                                (await s.calls.snapshot(s.binding)).model_dump(mode="json"), native_originals(p), root,
                                related_originals_sha256(s, h), await formal_attempt_original(s))
                            assert protected[-1]["checkpoint_version"] == 7
                            observer = start("finish", recovery=True)
                            assert await processes.wait(observer, timeout=120) == 0, "Recovery Worker failed; see stdout/stderr"
                            observed_result = await s.h.redis.blpop(gate + ":finish", timeout=1)
                            assert observed_result is not None and json.loads(observed_result[1])["processed"] == 0
                            assert json.loads(observed_result[1])["recovery_ports"] == {name: True for name in (
                                "controlled_case_available", "controlled_case_approval_expiry_observation_available",
                                "controlled_case_settlement_admission_available", "controlled_case_settlement_available",
                                "controlled_case_approval_settlement_recovery_available")}
                            observer_log = (tmp_path / f"ai-finish-{len(processes.children) - 1}.stderr").read_text(encoding="utf-8")
                            assert "controlled_case_approval_observe_expired_observed" in observer_log
                            assert "controlled_case_settlement_admission_rejected" in observer_log
                            observed = await s.h.tasks.get(accepted.task.id)
                            assert observed.status == "recovery_required" and observed.error_code == "execution_owner_expired"
                            assert (observed.attempt_id, observed.attempt_no, observed.worker_id) == (
                                current.attempt_id, current.attempt_no, current.worker_id)
                            assert observed.result_payload is None and observed.result_status is None
                            assert protected == ((await s.d.runs.get_run(s.item.run_id)).model_dump(mode="json"),
                                (await h.jobs.get_job(job.id)).model_dump(mode="json"),
                                (await s.calls.snapshot(s.binding)).model_dump(mode="json"), native_originals(p),
                                await s.h.tasks.get(h.task.id), related_originals_sha256(s, h), await formal_attempt_original(s))
                            events = [event for event in await s.h.store.list_events(s.session.id)
                                if event.type == "agent_task.recovery_required" and event.payload.get("task_id") == accepted.task.id]
                            assert len(events) == 1 and events[0].payload["execution_returned"] is False
                            classified = await process_facts(s, h, accepted.task.id)
                            repeated = start("finish", recovery=True)
                            assert await processes.wait(repeated, timeout=120) == 0
                            repeated_result = await s.h.redis.blpop(gate + ":finish", timeout=1)
                            assert repeated_result is not None and json.loads(repeated_result[1])["processed"] == 0
                            assert json.loads(repeated_result[1])["recovery_ports"] == json.loads(observed_result[1])["recovery_ports"]
                            repeated_log = (tmp_path / f"ai-finish-{len(processes.children) - 1}.stderr").read_text(encoding="utf-8")
                            assert "controlled_case_settlement_admission_rejected" in repeated_log
                            assert "controlled_case_approval_observe_expired_observed" not in repeated_log
                            assert await process_facts(s, h, accepted.task.id) == classified
                            assert len(sends) == expected_calls
                            assert (await s.h.redis.xpending(queue.stream, queue.group))["pending"] == 1
                            assert await s.h.redis.xlen(queue.stream + ":dead_letter") == 0
                            assert await s.h.redis.get(s.h.prefix + ":approval-producer-forbidden") is None
                            with postgres_connect(settings) as conn, conn.cursor() as cur:
                                cur.execute(f"SELECT count(*) AS n FROM {s.h.tasks._tasks} WHERE operation='case_settle'")
                                assert cur.fetchone()["n"] == 0
                                cur.execute(f"SELECT count(*) AS n FROM {s.h.tasks._attempts} WHERE task_id=%s", (accepted.task.id,))
                                assert cur.fetchone()["n"] == 1
                            (tmp_path / "recovery-outcome.json").write_text(json.dumps({"transport": transport,
                                "window": window, "task_status": observed.status, "error_code": observed.error_code,
                                "physical_attempt_no": observed.attempt_no, "expiry_events": len(events),
                                "recovery_workers": 2, "processed": 0, "calls": expected_calls,
                                "observer_exit": observer.returncode, "repeated_exit": repeated.returncode,
                                "recovery_ports": json.loads(observed_result[1])["recovery_ports"],
                                "load_requests": expected_loads, "phases": [call.phase for call in ledger.calls],
                                "actual_tokens": ledger.actual_tokens, "charged_tokens": ledger.charged_tokens,
                                "unknown_calls": ledger.unknown_calls, "classified_facts_sha256": classified}, indent=2), encoding="utf-8")
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT count(*) AS n FROM {settings.database.postgres_task_outbox_table} WHERE published_at IS NULL")
                            assert cur.fetchone()["n"] == 0
                        (tmp_path / "process-outcome.json").write_text(json.dumps({"transport": transport,
                            "window": window, "producer_exit": producer.returncode, "reader_exit": reader.returncode,
                            "reader_processed": int(committed), "case_version_id": formal.version.id,
                            "newer_version_id": formal.newer.id, "graph_calls": len(graph_calls),
                            "load_requests": len(loads), "actual_tokens": ledger.actual_tokens,
                            "charged_tokens": ledger.charged_tokens, "unknown_calls": ledger.unknown_calls,
                            "phases": [call.phase for call in ledger.calls], "facts_sha256": baseline,
                            "result_count": len(saved.results), "disconnected": disconnected}, indent=2), encoding="utf-8")
        finally:
            release.set()
