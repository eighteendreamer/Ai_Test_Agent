"""Approval terminal settlement reuses the sole atomic formal kernel."""
from copy import deepcopy
from dataclasses import replace
import asyncio
from threading import Event
from types import SimpleNamespace

import pytest

from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.execution_context import framework_owner_scope
from src.runtime.execution_context import graph_event_scope
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest
from tests.test_controlled_case_pending_approvals import pending_formal
from tests.test_controlled_case_approval_assessment import (
    approval_assessment_ready, approval_assessment, freeze, reader as assessment_reader,
)
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_projection_parts import checkpoint
from tests.test_controlled_case_approval_runtime import expire_lease
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.store import ContinuationLeaseLostError
from tests.test_controlled_case_approval_progress import implementation as progress
from tests.test_controlled_case_approval_repark import implementation as reparks
from tests.test_controlled_case_approval_wait import implementation as waits
from tests.test_controlled_case_approval_runtime import ports
from tests.test_controlled_case_approval_finalization import finalize


def reader(t):
    return ControlledCaseResultReader(t.p.s.h.tasks, approval_continuations=t.service,
        capabilities=replace(assessment_reader(t)._capabilities, controlled_case_approval_settlement_available=True))


async def complete(t, *, load=False):
    port = ControlledCaseSettlements(t.p.s.h.tasks)
    with framework_owner_scope(t.a.runtime_owner):
        return await (port.load if load else port.complete)(t.a.runtime_owner,
            native=t.outcome.graph_outcome.native_terminal, controlled_case_reader=reader(t))


@pytest.mark.asyncio
async def test_returned_settlement_heartbeat_does_not_attempt_live_owner_renewal(approval_assessment, caplog):
    t = approval_assessment
    await freeze(t)
    await complete(t)
    before = database_digest(t.p.s)
    caplog.clear()
    caplog.set_level("INFO")
    assert not await t.p.s.h.tasks.renew_framework_execution(t.a, 120)
    assert database_digest(t.p.s) == before
    assert not [r for r in caplog.records if r.name == "src.runtime.controlled_case_execution"]
    record, = [r for r in caplog.records if r.getMessage() == "framework_execution_renewal_closed"]
    assert record.task_id == t.a.id and record.attempt_id == t.a.attempt_id


@pytest.mark.asyncio
async def test_approval_assessment_settles_original_run_and_real_last_task_once(approval_assessment, monkeypatch):
    t, p = approval_assessment, approval_assessment.p
    asset = await freeze(t)
    original = deepcopy(checkpoint(p).checkpoint_payload)
    predecessors = await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(t.b.id)
    before = await p.s.d.runs.get_run(p.s.item.run_id)
    receipt = await complete(t)
    saved = await p.s.d.runs.get_run(p.s.item.run_id)
    result = next(r for r in saved.results if r.id == receipt.result_id)
    item = next(i for i in saved.items if i.id == p.s.item.id)
    attempt = next(a for a in saved.attempts if a.id == p.s.attempt.id)
    assert item.result_id == result.id and item.status == attempt.status == result.status == asset.completion.status == "passed"
    assert result.attempt_id == p.s.attempt.id and result.attempt_no == p.s.attempt.attempt_no
    assert result.model_dump(mode="json", include=set(type(asset.completion).model_fields)) == asset.completion.model_dump(mode="json")
    assert saved.run.stats.running == before.run.stats.running - 1 and saved.run.stats.passed == before.run.stats.passed + 1
    assert (await p.s.h.tasks.get(t.a.id)).status == "completed"
    assert predecessors == (await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(t.b.id))
    final = checkpoint(p)
    assert final.checkpoint_version == 13 and final.checkpoint_payload["settlement"] == receipt.model_dump(mode="json")
    for key in ("admission", "approval_history", "approval_admission", "decision_receipt", "runtime_result_asset", "projection_receipts", "assessment"):
        assert final.checkpoint_payload[key] == original[key]
    before_ack = database_digest(p.s)
    def forbidden(*args, **kwargs):
        raise AssertionError("Committed settlement ACK cannot call a business writer")
    monkeypatch.setattr(type(p.s.d.runs), "_complete_locked_item_in_transaction", forbidden)
    assert await complete(t) == await complete(t, load=True) == receipt
    assert database_digest(p.s) == before_ack and len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("lease", ["session", "owner", "formal"])
async def test_settlement_cannot_cross_original_deadline_during_last_audit(approval_assessment, monkeypatch, lease):
    import src.runtime.controlled_case_settlement as settlements

    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    fence, append = settlements.assert_runtime_owner, p.s.h.tasks._sessions.append_event_in_transaction
    def near_deadline(cur, settings, owner):
        expire_lease(p, cur, lease, delay="0.5 seconds")
        return fence(cur, settings, owner)
    def delay_audit(*args, **kwargs):
        result = append(*args, **kwargs)
        if args[2].type == "test_run.case_settled":
            args[0].execute("SELECT pg_sleep(0.6)")
        return result
    before = database_digest(p.s)
    with monkeypatch.context() as patch:
        patch.setattr(settlements, "assert_runtime_owner", near_deadline)
        patch.setattr(p.s.h.tasks._sessions, "append_event_in_transaction", delay_audit)
        with pytest.raises(ContinuationLeaseLostError):
            await complete(t)
    assert checkpoint(p).checkpoint_version == 12 and database_digest(p.s) == before
    receipt = await complete(t)
    assert (await p.s.d.runs.get_item(p.s.item.id)).result_id == receipt.result_id


def test_settlement_writer_is_default_off_and_independent_of_format():
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    assert caps.controlled_case_checkpoint_max_version == 14
    assert not caps.controlled_case_approval_settlement_available and not caps.controlled_case_approval_assessment_available


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["max12", "missing_assessment", "missing_finalizer", "missing_result"])
async def test_settlement_preflight_defers_before_begin_or_native_delivery(approval_assessment_ready, change):
    t, p = approval_assessment_ready, approval_assessment_ready.p
    values = {"max12": {"controlled_case_checkpoint_max_version": 12},
        "missing_assessment": {"controlled_case_approval_assessment_available": False},
        "missing_finalizer": {"controlled_case_approval_finalization_available": False},
        "missing_result": {"controlled_case_approval_result_available": False}}[change]
    caps = replace(reader(t)._capabilities, **values)
    runtime, worker = ports(p, caps=caps, continuation=t.service)
    before = database_digest(p.s)
    with pytest.raises(TaskDeferred, match="case_.*unavailable"):
        await runtime.execute(t.a, executor=worker, resource_id="incompatible-settlement", fencing_token=3)
    assert database_digest(p.s) == before and (await p.s.h.tasks.get(t.a.id)).status == "claimed"
    assert len(p.requests) == 1 and not p.effects


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing_port", "disabled", "max12"])
async def test_new_settlement_requires_explicit_enabled_compatible_original_port(approval_assessment, change):
    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    port = None if change == "missing_port" else ControlledCaseResultReader(p.s.h.tasks,
        approval_continuations=t.service, capabilities=replace(reader(t)._capabilities,
            **({"controlled_case_approval_settlement_available": False} if change == "disabled"
                else {"controlled_case_checkpoint_max_version": 12})))
    before = database_digest(p.s)
    with framework_owner_scope(t.a.runtime_owner), pytest.raises(TaskDeferred, match="case_.*unavailable"):
        await ControlledCaseSettlements(p.s.h.tasks).complete(t.a.runtime_owner,
            native=t.outcome.graph_outcome.native_terminal, controlled_case_reader=port)
    assert checkpoint(p).checkpoint_version == 12 and database_digest(p.s) == before


@pytest.mark.asyncio
async def test_no_assessment_or_no_settlement_cannot_gain_formal_completion(approval_assessment):
    t, p = approval_assessment, approval_assessment.p
    before = database_digest(p.s)
    with pytest.raises(RuntimeError, match="settlement is missing"):
        await complete(t, load=True)
    with pytest.raises(RuntimeError, match="assessment is missing"):
        await complete(t)
    assert database_digest(p.s) == before
    await freeze(t)
    before = database_digest(p.s)
    with pytest.raises(RuntimeError, match="settlement is missing"):
        await complete(t, load=True)
    assert database_digest(p.s) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["scope", "event_sink", "native", "session", "owner", "formal", "interrupt"])
async def test_new_settlement_keeps_owner_native_drain_and_all_live_fences(approval_assessment, change):
    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    native = deepcopy(t.outcome.graph_outcome.native_terminal)
    if change == "native":
        native.values["messages"][-1].content = "foreign terminal"
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if change in {"session", "owner", "formal"}:
            expire_lease(p, cur, change)
        elif change == "interrupt":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET interrupt_requested=TRUE WHERE id=%s", (t.a.id,))
    before = database_digest(p.s)
    with framework_owner_scope(None if change == "scope" else t.a.runtime_owner), graph_event_scope(object() if change == "event_sink" else None):
        with pytest.raises((ValueError, RuntimeError)):
            await ControlledCaseSettlements(p.s.h.tasks).complete(t.a.runtime_owner, native=native, controlled_case_reader=reader(t))
    assert checkpoint(p).checkpoint_version == 12 and database_digest(p.s) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_assessment_ready", [
    {"b_decision": "approved", "a_decision": "approved"},
    {"b_decision": "approved", "a_decision": "denied"},
    {"b_decision": "denied", "a_decision": "denied"},
    {"receipt": "false_actual"}, {"receipt": "empty_checks"}], indirect=True)
async def test_settlement_preserves_each_serial_decision_and_evidence_verdict(approval_assessment):
    t, p = approval_assessment, approval_assessment.p
    asset = await freeze(t)
    result = await p.s.d.runs.get_result((await complete(t)).result_id)
    options = t.options
    expected = ("failed" if options.get("receipt") == "false_actual" else
        "blocked" if options.get("receipt") == "empty_checks" or not p.effects else "passed")
    assert result.status == asset.completion.status == expected
    assert len(p.effects) == (options.get("a_decision", "approved") == "approved") + (options.get("b_decision", "denied") == "approved")
    assert len(p.requests) == 2 and (await p.s.h.tasks.get(t.a.id)).status == "completed"


@pytest.mark.asyncio
async def test_runtime_settles_only_after_draining_original_event_sink(approval_assessment_ready, monkeypatch):
    from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
    from src.runtime.execution_context import current_graph_event_sink

    t, p = approval_assessment_ready, approval_assessment_ready.p
    _, worker = ports(p, caps=reader(t)._capabilities, continuation=t.service)
    service = ControlledCaseSettlements(p.s.h.tasks)
    settle, observed = service.complete, []
    async def after_drain(*args, **kwargs):
        assert current_graph_event_sink() is None
        observed.append(True)
        return await settle(*args, **kwargs)
    monkeypatch.setattr(service, "complete", after_drain)
    from src.runtime.controlled_case_assessment import ControlledCaseAssessments
    outcome = await ControlledCaseRuntime(runtime_service=p.bridge.runtime, session_service=p.s.h.sessions,
        assessment_service=ControlledCaseAssessments(p.s.h.tasks), settlement_service=service).execute(
            t.a, executor=worker, resource_id="runtime-approval-settlement", fencing_token=3)
    assert len(observed) == 1 and outcome.settlement_receipt.assessment_sha256 == outcome.assessment_asset.asset_sha256
    assert checkpoint(p).checkpoint_version == 13 and (await p.s.h.tasks.get(t.a.id)).status == "completed"
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
async def test_terminal_reference_ack_is_read_only_without_a_live_owner_or_writer_gate(approval_assessment, monkeypatch):
    from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService
    from src.schemas.runtime_binding import RuntimeExecutionOwner
    import src.runtime.controlled_case_settlement as settlements

    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    receipt = await complete(t)
    raw = wire(p, t.a.id)
    port = ControlledCaseResultReader(p.s.h.tasks, approval_continuations=t.service,
        capabilities=replace(reader(t)._capabilities, controlled_case_approval_settlement_available=False,
            controlled_case_available=False, controlled_case_approval_claim_available=False,
            controlled_case_approval_result_available=False,
            controlled_case_approval_delivery_available=False, controlled_case_approval_finalization_available=False,
            controlled_case_approval_assessment_available=False))
    before = database_digest(p.s)
    def forbidden(*args, **kwargs):
        raise AssertionError("Terminal ACK must neither construct an owner nor execute or write")
    for name in ("assert_runtime_owner",):
        monkeypatch.setattr(settlements, name, forbidden)
    monkeypatch.setattr(RuntimeExecutionOwner, "__init__", forbidden)
    monkeypatch.setattr(AgentCaseAssessmentService, "assess_from_evidence", forbidden)
    monkeypatch.setattr(type(p.s.d.runs), "_complete_locked_item_in_transaction", forbidden)
    monkeypatch.setattr(p.s.h.tasks, "_update_status", forbidden)
    monkeypatch.setattr(p.s.h.sessions, "_finalize_runtime_result", forbidden)
    assert await ControlledCaseSettlements(p.s.h.tasks).acknowledge_delivery(raw,
        capabilities=port._capabilities, controlled_case_reader=port) == receipt
    assert database_digest(p.s) == before
    assert await waits(p).read_state(wire(p, p.h.task.id), capabilities=port._capabilities) == t.root
    assert await progress(p).read(wire(p, t.b.id), capabilities=port._capabilities) == t.parent
    await reparks(p).acknowledge_delivery(wire(p, t.b.id), capabilities=port._capabilities)
    assert database_digest(p.s) == before and len(p.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["result", "task", "clear_lease", "checkpoint", "audit", "ack_loss", "cancel_waiter"])
async def test_settlement_business_rows_and_receipt_share_one_real_transaction(approval_assessment, monkeypatch, failure):
    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    service, tasks, store = ControlledCaseSettlements(p.s.h.tasks), p.s.h.tasks, type(p.s.d.runs)
    material, append = ControlledCaseSettlements._material, tasks._sessions.append_event_in_transaction
    entered, release, finished = Event(), Event(), Event()
    def fail_after(original, matches=lambda args: True):
        def write(*args, **kwargs):
            value = original(*args, **kwargs)
            if matches(args):
                raise RuntimeError("isolated approval settlement rollback")
            return value
        return write
    def audit(*args, **kwargs):
        value = append(*args, **kwargs)
        if args[2].type == "test_run.case_settled":
            if failure == "audit":
                raise RuntimeError("isolated approval settlement rollback")
            if failure == "cancel_waiter":
                entered.set()
                assert release.wait(60)
        return value
    def finish(self, *args, **kwargs):
        try:
            value = material(self, *args, **kwargs)
            if failure == "ack_loss":
                raise RuntimeError("isolated approval settlement ACK loss")
            return value
        finally:
            finished.set()
    before = database_digest(p.s)
    with monkeypatch.context() as patch:
        patch.setattr(ControlledCaseSettlements, "_material", finish)
        patch.setattr(tasks._sessions, "append_event_in_transaction", audit)
        if failure == "result":
            patch.setattr(store, "_complete_locked_item_in_transaction", fail_after(store._complete_locked_item_in_transaction))
        elif failure == "checkpoint":
            patch.setattr(store, "_write_attempt", fail_after(store._write_attempt, lambda args: args[2].checkpoint_version == 13))
        elif failure in {"task", "clear_lease"}:
            name = "_update_status" if failure == "task" else "_clear_lease"
            patch.setattr(tasks, name, fail_after(getattr(tasks, name)))
        operation = asyncio.create_task(complete(t))
        if failure == "cancel_waiter":
            try:
                assert await asyncio.to_thread(entered.wait, 60)
                operation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await operation
            finally:
                release.set()
                assert await asyncio.to_thread(finished.wait, 60)
        else:
            with pytest.raises(RuntimeError, match="isolated approval settlement"):
                await operation
    committed = failure in {"ack_loss", "cancel_waiter"}
    assert checkpoint(p).checkpoint_version == (13 if committed else 12)
    if not committed:
        assert database_digest(p.s) == before
    else:
        def forbidden(*args, **kwargs):
            raise AssertionError("Unknown committed ACK cannot run any business mutation")
        monkeypatch.setattr(store, "_complete_locked_item_in_transaction", forbidden)
    receipt = await complete(t, load=committed)
    events = await p.s.h.store.list_events(p.s.session.id)
    assert len([e for e in events if e.type == "test_run.case_settled"]) == 1
    assert len([e for e in events if e.type == "agent_task.completed" and e.payload.get("task_id") == t.a.id]) == 1
    assert (await p.s.d.runs.get_item(p.s.item.id)).result_id == receipt.result_id
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
async def test_concurrent_settlement_and_reference_duplicates_keep_one_original_result(approval_assessment):
    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    a, b = await asyncio.gather(complete(t), complete(t))
    assert a == b
    before = database_digest(p.s)
    port = ControlledCaseSettlements(p.s.h.tasks)
    returned = await asyncio.gather(*(port.acknowledge_delivery(wire(p, t.a.id),
        capabilities=reader(t)._capabilities, controlled_case_reader=reader(t)) for _ in range(3)))
    assert returned == [a] * 3 and database_digest(p.s) == before
    assert len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["task", "owner", "result", "assessment", "decision", "parent_return", "artifact", "native", "audit", "future_field", "old_reader"])
async def test_terminal_reference_ack_rejects_original_drift_without_repair(approval_assessment, monkeypatch, changed):
    from src.runtime.controlled_case_settlement import settlement_event
    from src.schemas.framework_approval import approval_value_hash

    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    receipt = await complete(t)
    caps = reader(t)._capabilities
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if changed == "task":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET error_code='foreign' WHERE id=%s", (t.a.id,))
        elif changed == "owner":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks}_runtime SET execution_state='failed' WHERE binding_id=%s", (p.s.binding.binding_id,))
        elif changed == "result":
            cur.execute(f"UPDATE {p.s.d.runs._result_table} SET record=record || '{{\"foreign\":true}}'::jsonb WHERE id=%s", (receipt.result_id,))
        elif changed == "decision":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks}_decision SET applied_at=NULL WHERE approval_id=%s", (t.a.reference_id,))
        elif changed == "parent_return":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET result_payload=NULL WHERE id=%s", (t.b.id,))
        elif changed == "artifact":
            cur.execute(f"UPDATE {p.h.settings.database.postgres_tool_artifact_table} SET content_text='foreign' WHERE tool_job_id=%s", (p.effects[0][2],))
        elif changed == "audit":
            from src.schemas.controlled_case_admission import read_result_checkpoint
            cur.execute(f"DELETE FROM {p.h.settings.database.postgres_event_table} WHERE id=%s",
                (settlement_event(receipt, read_result_checkpoint(checkpoint(p))).id,))
        elif changed == "native":
            proof = t.outcome.graph_outcome.native_terminal.proof
            cur.execute(f"UPDATE {p.h.settings.deep_agents.checkpoint_schema}.checkpoints SET "
                "metadata=jsonb_set(metadata,'{source}','\"update\"') WHERE checkpoint_id=%s", (proof.checkpoint_id,))
        elif changed == "old_reader":
            caps = replace(caps, controlled_case_checkpoint_max_version=12)
        else:
            saved = checkpoint(p)
            raw = deepcopy(saved.checkpoint_payload)
            if changed == "assessment":
                raw["assessment"]["completion"]["summary"] = "foreign assessment"
                value = raw["assessment"]
                value["asset_sha256"] = approval_value_hash({k: v for k, v in value.items() if k != "asset_sha256"})
            else:
                raw["future_field"] = True
            p.s.d.runs._write_attempt(cur, saved.model_copy(update={"checkpoint_payload": raw}))
    before = database_digest(p.s)
    with pytest.raises((ValueError, RuntimeError, TaskDeferred)):
        await ControlledCaseSettlements(p.s.h.tasks).acknowledge_delivery(wire(p, t.a.id),
            capabilities=caps, controlled_case_reader=ControlledCaseResultReader(p.s.h.tasks,
                approval_continuations=t.service, capabilities=caps))
    assert database_digest(p.s) == before and len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_single_schema7_history_settlement_and_reference_ack(approval_assessment):
    t = approval_assessment
    await freeze(t)
    receipt = await complete(t)
    assert checkpoint(t.p).checkpoint_payload["approval_history"]["schema_version"] == 7
    assert await ControlledCaseSettlements(t.p.s.h.tasks).acknowledge_delivery(wire(t.p, t.a.id),
        capabilities=reader(t)._capabilities, controlled_case_reader=reader(t)) == receipt
    assert len(t.p.requests) == 2 and len(t.p.effects) == 1


@pytest.mark.asyncio
async def test_settled_schema13_is_read_only_and_does_not_allow_old_live_finalizer(approval_assessment):
    from src.runtime.framework_projection_source import ControlledCaseProjectionSource, save_projection_manifest
    from src.schemas.controlled_case_admission import read_result_checkpoint

    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    receipt = await complete(t)
    before = database_digest(p.s)
    with pytest.raises(ContinuationLeaseLostError):
        await finalize(t)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        locked = ControlledCaseSettlements(p.s.h.tasks)._lock(cur, t.a.runtime_owner)
        source = ControlledCaseProjectionSource(locked[0], t.a.runtime_owner, read_result_checkpoint(locked[0].attempt))
        with pytest.raises(RuntimeError, match="read-only"):
            save_projection_manifest(cur, p.h.settings, source, source.source_manifest, message_version=27)
    assert database_digest(p.s) == before and await complete(t, load=True) == receipt


@pytest.mark.asyncio
async def test_projection_source_reads_complete_approval_history_once_per_locked_result(approval_assessment, monkeypatch):
    from src.runtime.framework_projection_source import lock_result_source

    t, p = approval_assessment, approval_assessment.p
    resolve, calls = ControlledCaseResultReader.original_input_in_transaction, []
    def observed(self, *args, **kwargs):
        calls.append(True)
        return resolve(self, *args, **kwargs)
    monkeypatch.setattr(ControlledCaseResultReader, "original_input_in_transaction", observed)
    before = database_digest(p.s)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        source, task = lock_result_source(cur, p.h.settings, t.a.runtime_owner,
            controlled_case_native=t.outcome.graph_outcome.native_terminal, controlled_case_reader=reader(t))
        assert source.original_input == p.s.asset and task["id"] == t.a.id
        assert source.checkpoint.runtime_result_asset == t.outcome.result_asset
    assert calls == [True]
    assert database_digest(p.s) == before and len(p.requests) == 2 and len(p.effects) == 1
