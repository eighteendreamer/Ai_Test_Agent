"""Original PG outbox -> Redis Worker -> formal AI load, with local suppliers.

No process boundary is claimed here. Provider replies/configuration/planning
are controlled; original workers, graph/SDK, stores and domain Runner are real.
"""
import asyncio
from copy import deepcopy
from dataclasses import replace
import json
from threading import Event
from types import SimpleNamespace

import pytest
from langchain_core.messages import messages_to_dict

from src.application.deep_agents.framework_transcript import deserialize_messages
from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.application.report_service import ReportService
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
from src.schemas.framework_approval import approval_value_hash
from src.schemas.session import ApprovalDecisionRequest
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness, reviewed_case, workload
from tests.test_ai_stream_controlled_case import formal_source, provider_replies, prepare_ai_input, live, ai_load_caps
from tests.test_ai_stream_load import evidence_scope
from tests.test_ai_stream_load_tool import KEY, tool_scope, load_artifact
from tests.test_controlled_case_executor import execution
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_approval_dispatch import dispatch_caps, worker
from tests.test_controlled_case_pending_approvals import native_originals
from tests.test_framework_chat_models import TRANSPORTS, _config, _provider


async def facts(s, h, approval_task_id):
    # Hash complete originals in memory; no authority-bearing snapshots in
    # exports or pytest equality diagnostics.
    rows = {"run": (await s.d.runs.get_run(s.item.run_id)).model_dump(mode="json"),
        "root": (await s.h.tasks.get(h.task.id)).model_dump(mode="json"),
        "approval": (await s.h.tasks.get(approval_task_id)).model_dump(mode="json"),
        "jobs": [row.model_dump(mode="json") for row in await h.jobs.list_jobs(session_id=s.session.id)],
        "ledger": (await s.calls.snapshot(s.binding)).model_dump(mode="json"),
        "events": [row.model_dump(mode="json") for row in await s.h.store.list_events(s.session.id)]}
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT to_jsonb(row) AS original FROM {h.settings.database.postgres_session_table} row WHERE id=%s",
            (s.session.id,))
        rows["session"] = cur.fetchone()["original"]
    rows["native"] = native_originals(SimpleNamespace(h=h))
    return approval_value_hash(rows)


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("scenario", ["approved", "denied", "committed_reply_lost"])
async def test_actual_outbox_and_worker_keep_one_reviewed_ai_result(formal_harness, tmp_path, monkeypatch,
        caplog, transport, scenario):
    decision = "denied" if scenario == "denied" else "approved"
    arguments, receipt, target = {}, {"schema_version": 1, "steps": []}, []
    entered, release = Event(), Event()
    counts = {"resource": 0, "dual_owner": 0}
    observed_owners = []
    loads = []
    def write_body(handler, raw):
        if loads and not release.is_set():
            handler.wfile.flush()
            entered.set()
            assert release.wait(20), "Original owner/resource monitor did not renew during the SDK request"
        handler.wfile.write(raw)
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
                            h, runtime_port=True, model_key=configuration.key):
                        assert h.task.status == "queued" and h.task.attempt_no == 0
                        h.tool_registry.get(KEY).input_schema = deepcopy(s.asset.runtime_preparation.initial_state[
                            "context_bundle"]["framework_tool_descriptors"][0]["input_schema"])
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
                            stream=h.settings.orchestration.agent_task_v2_stream,
                            group="reviewed-ai-worker", client=s.h.redis)
                        await queue.connect()
                        p = SimpleNamespace(s=s, h=h)
                        def forbid(*args, **kwargs):
                            pytest.fail("Read-only Worker delivery acquired an owner or re-executed business work")
                        # Generic message claim/finish must never substitute for
                        # original formal ownership and atomic case settlement.
                        monkeypatch.setattr(s.h.tasks, "claim", forbid)
                        monkeypatch.setattr(s.h.tasks, "finish", forbid)
                        initial_wire = wire(p, h.task.id)
                        assert await s.h.outbox.relay_once(queue) == 1
                        assert await worker(p, queue, dispatcher, name="ai-initial-worker").run_once() == 1
                        assert len(graph_calls) == 1 and loads == []
                        assert (await s.d.runs.get_item(s.item.id)).status == "waiting_approval"
                        original_task = await s.h.tasks.get(h.task.id)
                        waited = await waits.read_state_for_task(h.task.id, capabilities=caps)
                        assert original_task.status == "completed" and original_task.result_status == "waiting_approval"
                        assert (await s.h.redis.xpending(queue.stream, queue.group))["pending"] == 0
                        assert await s.h.resources.list_active() == []
                        job, = await h.jobs.list_jobs(session_id=s.session.id)
                        assert job.status.value == "waiting_approval" and job.input_payload == arguments
                        checks = [{"name": "finite reviewed samples", "expected_path_tokens": ["expected_completed_samples"],
                            "operator": "equals", "observations": [{"call_id": job.call_id,
                                "output_path_tokens": ["metrics", "ai_stream", "sample_count"]}]}] if decision == "approved" else []
                        receipt["steps"] = [{"item_key": "target", "status": "blocked" if decision == "denied" else "passed",
                            "summary": "Finite sample count only; no AI SLA judgment.", "checks": checks, "outputs": {}}]
                        accepted = await dispatcher.submit_case_approval(s.item.id, waited.state["tool_results"][0]["approval_id"],
                            ApprovalDecisionRequest(decision=decision))
                        approval_id = accepted.task.id
                        approval_wire = wire(p, approval_id)
                        assert len(graph_calls) == 1 and loads == []
                        assert await s.h.outbox.relay_once(queue) == 1
                        renew_resource, renew_owner = s.h.resources.renew, s.h.tasks.renew_framework_execution
                        def released_when_renewed():
                            if counts["resource"] >= 2 and counts["dual_owner"] >= 2:
                                release.set()
                        async def resource_renew(*args, **kwargs):
                            outcome = await renew_resource(*args, **kwargs)
                            if outcome and entered.is_set() and not release.is_set():
                                counts["resource"] += 1
                                released_when_renewed()
                            return outcome
                        async def owner_renew(task, *args, **kwargs):
                            outcome = await renew_owner(task, *args, **kwargs)
                            if outcome and entered.is_set() and not release.is_set():
                                counts["dual_owner"] += 1
                                observed_owners.append({"task_id": task.id,
                                    "attempt_id": task.attempt_id, "owner_epoch": task.runtime_owner.owner_epoch,
                                    "execution_attempt_id": task.runtime_owner.controlled_case_lease.run_item_execution_attempt_id})
                                released_when_renewed()
                            return outcome
                        monkeypatch.setattr(s.h.resources, "renew", resource_renew)
                        monkeypatch.setattr(s.h.tasks, "renew_framework_execution", owner_renew)
                        execute = runtime.execute
                        async def lost_reply(*args, **kwargs):
                            outcome = await execute(*args, **kwargs)
                            assert outcome.settlement_receipt is not None
                            raise ConnectionError("Controlled committed AI load reply loss")
                        if scenario == "committed_reply_lost":
                            monkeypatch.setattr(runtime, "execute", lost_reply)
                        processed = await worker(p, queue, dispatcher, name="ai-approval-worker").run_once()
                        expected_processed = 0 if scenario == "committed_reply_lost" else 1
                        (tmp_path / "worker-return.json").write_text(json.dumps({"processed": processed,
                            "expected_processed": expected_processed, "graph_requests": len(graph_calls),
                            "load_requests": len(loads), "monitor": counts,
                            "task_status": (await s.h.tasks.get(approval_id)).status,
                            "deferrals": [{"event": record.getMessage(),
                                "reason": getattr(record, "defer_reason", None),
                                "error_type": getattr(record, "error_type", None)} for record in caplog.records
                                if record.getMessage().startswith("agent_case_execution_deferred")]}, indent=2), encoding="utf-8")
                        assert processed == expected_processed
                        assert (await s.h.tasks.get(approval_id)).status == "completed"
                        assert (await s.h.redis.xpending(queue.stream, queue.group))["pending"] == (1 - expected_processed)
                        assert await s.h.redis.xlen(queue.stream + ":dead_letter") == 0
                        assert await s.h.resources.list_active() == []
                        ledger = await s.calls.snapshot(s.binding)
                        saved = await s.d.runs.get_run(s.item.run_id)
                        assert len(saved.results) == 1 and saved.results[0].attempt_id == s.attempt.id
                        assert saved.results[0].status == ("blocked" if decision == "denied" else "passed")
                        assert await s.h.tasks.get(h.task.id) == original_task
                        assert ledger.reserved_calls == len(sends) == (2 if decision == "denied" else 5)
                        assert ledger.actual_tokens == len(sends) * 10
                        assert len(graph_calls) == 2 and len(loads) == (0 if decision == "denied" else 3)
                        if decision == "approved":
                            assert entered.is_set() and release.is_set() and min(counts.values()) >= 2
                            assert all(row["task_id"] == approval_id and row["execution_attempt_id"] == s.attempt.id
                                and row["owner_epoch"] > waited.owner_epoch for row in observed_owners)
                            job = await h.jobs.get_job(job.id)
                            source = job.output_payload["ai_stream_load"]["case_source"]
                            assert source["case_version_id"] == formal.version.id != formal.newer.id
                            artifact = load_artifact(job.output_payload)
                            assert job.output_payload["verdict"] == "baseline"
                            assert job.output_payload["metrics"]["ai_stream_load"]["case_source"] == source
                            page = await ReportService(store=s.h.store, tool_job_service=h.jobs).list_reports_page(limit=100)
                            entry = next(row for row in page.items if row.session.id == s.session.id)
                            assert entry.report_meta["ready"] and entry.report_meta["tool_job_id"] == job.id
                            assert entry.report_meta["verdict"] == "baseline"
                            original = await h.policy._evidence._objects.read_object_uri(artifact["path"])
                            (tmp_path / "worker-load-original.json").write_bytes(original["content"])
                        snapshot, = await s.h.store.list_snapshots(s.session.id)
                        detail = await s.d.runs.get_execution_detail(s.item.run_id, s.item.id, s.attempt.id)
                        checkpoint = next(row for row in detail.attempts if row.id == s.attempt.id)
                        original_result = checkpoint.checkpoint_payload["runtime_result_asset"]["runtime_result"]
                        assert snapshot.graph_state["framework_messages"] == original_result["state"]["framework_messages"]
                        native = deserialize_messages(snapshot.graph_state["framework_messages"])
                        assert [message.type for message in native] == ["human", "ai", "tool", "ai"]
                        assert messages_to_dict(native[:1]) == s.asset.graph_input.framework_messages
                        baseline = await facts(s, h, approval_id)
                        # Close all writer switches; strict readers can still
                        # acknowledge THIS original committed delivery.
                        disabled = {name: False for name in vars(caps) if name.endswith("_available")
                            and name.startswith("controlled_case")}
                        dispatcher.set_framework_capabilities(replace(caps, **disabled))
                        monkeypatch.setattr(runtime, "execute", forbid)
                        monkeypatch.setattr(executor, "execute", forbid)
                        monkeypatch.setattr(h.models, "invoke", forbid)
                        monkeypatch.setattr(h.adapter, "execute_frozen", forbid)
                        monkeypatch.setattr(h.runner, "execute_ai_stream_load", forbid)
                        monkeypatch.setattr(s.h.resources, "acquire", forbid)
                        monkeypatch.setattr(s.h.tasks, "claim_controlled_case", forbid)
                        monkeypatch.setattr(runtime, "claim_approval_delivery", forbid)
                        acknowledgments = 0
                        if scenario == "committed_reply_lost":
                            await asyncio.sleep(.35)
                            acknowledgments += await worker(p, queue, dispatcher, name="ai-commit-reader").run_once()
                            assert acknowledgments == 1
                        for raw in (initial_wire, approval_wire):
                            await queue.enqueue(raw)
                            assert await worker(p, queue, dispatcher, name="ai-duplicate-reader").run_once() == 1
                            acknowledgments += 1
                        assert await facts(s, h, approval_id) == baseline
                        assert len(sends) == (2 if decision == "denied" else 5)
                        assert (await s.h.redis.xpending(queue.stream, queue.group))["pending"] == 0
                        assert await s.h.resources.list_active() == []
                        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT count(*) AS n FROM {h.settings.database.postgres_task_outbox_table} "
                                "WHERE published_at IS NULL")
                            assert cur.fetchone()["n"] == 0
                        (tmp_path / "worker-outcome.json").write_text(json.dumps({"transport": transport, "scenario": scenario,
                            "case_version_id": formal.version.id, "newer_version_id": formal.newer.id,
                            "status": saved.results[0].status, "model_calls": len(sends), "load_requests": len(loads),
                            "actual_tokens": ledger.actual_tokens, "monitor": counts,
                            "observed_owners": observed_owners, "readonly_acks": acknowledgments,
                            "native_messages": messages_to_dict(native), "original_facts_sha256": baseline}, indent=2), encoding="utf-8")
        finally:
            release.set()
