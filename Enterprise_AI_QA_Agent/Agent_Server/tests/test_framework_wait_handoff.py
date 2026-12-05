"""A pending native return is not permission to replay an external effect.

Official framework/PG/Redis and independent OS Workers; the domain completion
is a controlled receipt committed by its still-valid original owner.
"""
import asyncio
import json
import multiprocessing
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage, ToolMessage

from src.application.deep_agents.framework_transcript import deserialize_messages
from src.application.deep_agents.native_terminal import require_closed_native_messages
from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeError
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.execution_context import framework_owner_scope, current_framework_owner
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired, framework_approval_tables
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.framework_approval import FrameworkInterruptLink, approval_value_hash
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.framework_tool_projection import FrameworkToolProjection, TOOL_PROJECTION_KEY, TOOL_PROJECTION_VERSION_KEY
from src.schemas.session import ApprovalDecisionRequest
from src.schemas.tool_job import ToolJobStatus
from tests.framework_worker_diagnostics import framework_worker_process
from tests.test_framework_task_control import owner_row, wait_gate
from tests.test_framework_approval_recovery import expire, run_delivery
from tests.test_framework_approval_graph_input import prepared_approval_runtime
from tests.test_framework_approval_runtime import fresh_runtime_harness
from tests.test_framework_tool_authority import (
    harness, checkpoint_harness, projection_harness, continuation_harness,
    runtime_harness, claim_decision, receipt, resume, Model,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["completed", "failed", "unknown"])
async def test_legacy_unsettled_return_handoff(runtime_harness, monkeypatch, tmp_path, terminal):
    await exercise_wait_handoff(runtime_harness, monkeypatch, tmp_path, terminal, projection_version=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal", ["completed", "failed", "unknown"])
async def test_prepared_unsettled_return_handoff(prepared_approval_runtime, monkeypatch, tmp_path, terminal):
    h = prepared_approval_runtime
    session = await h.store.get_session(h.session_id)
    assert session.metadata["pending_turn"]["context_bundle"][TOOL_PROJECTION_VERSION_KEY] == 3
    links, _ = framework_approval_tables(h.settings)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT link FROM {links} WHERE binding_id=%s", (h.binding.binding_id,))
        native_links = [FrameworkInterruptLink.model_validate(row["link"]) for row in cur.fetchall()]
    assert {link.tool_call_id for link in native_links} == {"A", "B"}
    h.proposals = {link.tool_call_id: SimpleNamespace(link=link,
        approval=SimpleNamespace(id=link.approval_id), job=SimpleNamespace(id=link.tool_job_id))
        for link in native_links}
    await exercise_wait_handoff(h, monkeypatch, tmp_path, terminal, projection_version=3)


async def exercise_wait_handoff(h, monkeypatch, tmp_path, terminal, *, projection_version):
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:wait-handoff:v2"
    accepted = await h.dispatcher.submit_approval(h.session_id, h.proposals["A"].approval.id,
        ApprovalDecisionRequest(decision="denied"))
    await run_delivery(h, accepted.task.id)
    assert (await h.tasks.get(accepted.task.id)).status == "completed"
    model_calls = []
    original_model = Model._agenerate

    async def count_model(self, *args, **kwargs):
        model_calls.append(True)
        return await original_model(self, *args, **kwargs)

    async def wait_after_effect(arguments, context):
        h.effects.append((arguments["value"], context.tool_job_id))
        return {"status": "waiting_resource", "waiting_reason": "browser_lease_lost"}

    monkeypatch.setattr(Model, "_agenerate", count_model)
    h.runtime._tool_runtime_service._handlers["inspect_value"] = wait_after_effect
    async def original_domain_completion(job):
        # Trusted test-domain receipt while the original owner is STILL valid.
        # No terminal evidence is invented after an owner has been revoked.
        if terminal == "completed":
            return await h.jobs.mark_completed(job.id, summary="controlled original completion", output_payload={})
        if terminal == "failed":
            return await h.jobs.mark_failed(job.id, summary="controlled original failure",
                error_message="controlled known failure", output_payload={"error": "controlled known failure"})
        return job

    if projection_version is None:
        task = await claim_decision(h)
        with pytest.raises(DeepAgentRuntimeError) as caught:
            await resume(h, task)
        assert isinstance(caught.value.__cause__, FrameworkApprovalRecoveryRequired)
        waiting = await h.jobs.get_job(h.proposals["B"].job.id)
        assert waiting.status == ToolJobStatus.waiting_resource and waiting.output_payload == {}
        with framework_owner_scope(task.runtime_owner):
            job = await original_domain_completion(waiting)
        origin = await expire(h, task)
    else:
        # The current prepared producer must use the real SessionService entry;
        # it supplies frozen graph inputs, event and runtime-result callbacks.
        submitted = await h.dispatcher.submit_approval(h.session_id, h.proposals["B"].approval.id,
            ApprovalDecisionRequest(decision="approved"))
        execute = h.runtime._execute_deep_agent_turn
        observed = {}

        async def finish_domain_before_error(*args, **kwargs):
            try:
                return await execute(*args, **kwargs)
            except DeepAgentRuntimeError as exc:
                assert isinstance(exc.__cause__, FrameworkApprovalRecoveryRequired)
                waiting = await h.jobs.get_job(h.proposals["B"].job.id)
                assert waiting.status == ToolJobStatus.waiting_resource and waiting.output_payload == {}
                observed["owner"] = current_framework_owner()
                assert observed["owner"] is not None
                observed["job"] = await original_domain_completion(waiting)
                raise

        monkeypatch.setattr(h.runtime, "_execute_deep_agent_turn", finish_domain_before_error)
        await run_delivery(h, submitted.task.id)
        origin = await h.tasks.get(submitted.task.id)
        assert origin.status == "failed" and origin.error_code == "DeepAgentRuntimeError"
        task = origin.model_copy(update={"runtime_owner": observed["owner"]})
        job = observed["job"]
    assert h.effects == [("B", job.id)] and model_calls == []
    assert receipt(h).applied_at is None
    with framework_owner_scope(task.runtime_owner), pytest.raises(ContinuationLeaseLostError):
        await h.jobs.mark_completed(job.id, summary="late stale overwrite", output_payload={"wrong": True})
    assert await h.jobs.get_job(job.id) == job
    recovery = await h.tasks.ensure_framework_reconciliation(task.id)
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="control-v2", client=h.redis)
    await queue.connect()
    processes = []
    ctx = multiprocessing.get_context("spawn")

    async def replacement(mode, pause_at="none"):
        assert await h.outbox.relay_once(queue, limit=10) >= 1
        child = ctx.Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, pause_at, mode))
        processes.append(child)
        child.start()
        oracle = None
        if pause_at == "after_applied":
            phase = await wait_gate(h.redis, f"{h.prefix}:control:entered", 45, process=child)
            assert phase[1] == pause_at
            oracle = json.loads(await h.redis.get(f"{h.prefix}:graph-return-oracle"))
            (tmp_path / "native-return-oracle.json").write_text(json.dumps(oracle, indent=2), encoding="utf-8")
            await h.redis.rpush(f"{h.prefix}:control:release", "continue")
        await asyncio.to_thread(child.join, 45)
        phases = [(x.operation, x.status, x.error_code) for x in await h.tasks.list_session(h.session_id)]
        assert child.exitcode == 0, (child.pid, child.is_alive(), child.exitcode, phases)
        return oracle

    try:
        # The reconciliation-only Worker forbids graph/model/tool entry.
        await replacement("drain")
        reconciled = await h.tasks.get(recovery.id)
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None
        assert await h.redis.get(f"{h.prefix}:framework-adapter-calls") is None
        assert model_calls == [] and h.effects == [("B", job.id)]
        if terminal == "unknown":
            assert reconciled.status == "recovery_required" and reconciled.result_payload is None
            assert not [x for x in await h.tasks.list_session(h.session_id) if x.operation == "approval_recover"]
            assert receipt(h).applied_at is None
        else:
            assert reconciled.status == "completed" and reconciled.result_status == "reconciled"
            successor_id = reconciled.result_payload["successor_task_id"]
            assert successor_id != task.id
            oracle = await replacement(None, "after_applied")
            successor = await h.tasks.get(successor_id)
            assert successor.status == "completed", successor.error_code
            current_owner = owner_row(h)
            assert successor.attempt_id != task.attempt_id
            assert current_owner["task_id"] == successor.id and current_owner["attempt_id"] == successor.attempt_id
            assert current_owner["owner_epoch"] > task.runtime_owner.owner_epoch
            assert receipt(h).applied_at is not None
            assert await h.redis.get(f"{h.prefix}:framework-effects") is None
            assert await h.redis.get(f"{h.prefix}:framework-adapter-calls") == "1"
            snapshot = await h.store.get_latest_snapshot(h.session_id)
            assert snapshot.graph_state["framework_messages"] == oracle["framework_messages"]
            assert snapshot.graph_state["model_response_summary"]["native_terminal"] == oracle["metadata"]["native_terminal"]
            (tmp_path / "completed-snapshot.json").write_text(snapshot.model_dump_json(indent=2), encoding="utf-8")
            native = deserialize_messages(snapshot.graph_state["framework_messages"])
            require_closed_native_messages(native)
            selected, = [x for x in native if isinstance(x, ToolMessage)
                and x.tool_call_id == h.proposals["B"].link.tool_call_id]
            if projection_version is None:
                # Historical raw-native writers have no typed artifact slot.
                assert selected.status == "success" and selected.name == h.proposals["B"].link.tool_name
                payload = json.loads(selected.content)
                assert payload["status"] == terminal and payload["output"] == job.output_payload
                assert payload["job_id"] == job.id and payload["call_id"] == job.call_id
            else:
                material = FrameworkToolProjection.from_tool_message(selected, binding=h.binding, source=h.proposals["B"].link)
                assert material.schema_version == 2
                applied = receipt(h).proof["application"]
                assert applied["tool_job_id"] == job.id and applied["tool_job_status"] == terminal
                assert applied["tool_call_id"] == selected.tool_call_id
                assert applied["tool_output_hash"] == approval_value_hash(job.output_payload)
                assert material.record.started_at == job.started_at and material.record.completed_at == job.completed_at
                assert material.record.status == terminal and material.record.output == job.output_payload
            assert len([x for x in native if isinstance(x, AIMessage)]) == 2
            assert (await h.store.get_session(h.session_id)).metadata.get("pending_turn") == {}
        assert await h.tasks.get(task.id) == origin
        assert await h.jobs.get_job(job.id) == job
        (tmp_path / "wait-handoff.json").write_text(json.dumps({
            "scope": "official framework/PG/Redis; spawned Workers; controlled original-domain receipt",
            "terminal": terminal, "projection_version": projection_version, "origin_status": origin.status,
            "reconciliation_status": reconciled.status, "worker_pids": [x.pid for x in processes],
            "worker_exitcodes": [x.exitcode for x in processes],
            "parent_model_calls": len(model_calls), "original_effects": len(h.effects),
            "replacement_effects": await h.redis.get(f"{h.prefix}:framework-effects"),
            "adapter_calls": await h.redis.get(f"{h.prefix}:framework-adapter-calls"),
            "receipt_applied": receipt(h).applied_at is not None,
        }, indent=2), encoding="utf-8")
    finally:
        await h.redis.rpush(f"{h.prefix}:control:release", "continue")
        for child in processes:
            if child.is_alive():
                child.terminate()
            await asyncio.to_thread(child.join, 5)
        await queue.close()
