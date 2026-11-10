"""A lost approval producer uses the original settlement-only recovery kernel."""
from copy import deepcopy
from dataclasses import replace
import asyncio
from threading import Event

import pytest
import pytest_asyncio

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.runtime.controlled_case_settlement_recovery import ControlledCaseSettlementRecovery
from src.runtime.controlled_case_recovery_settlement import ControlledCaseRecoverySettlement
from src.runtime.store import ContinuationLeaseLostError
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.framework_approval import approval_value_hash
from src.schemas.runtime_binding import RuntimeExecutionOwner
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_assessment import approval_assessment_ready, approval_assessment, freeze
from tests.test_controlled_case_approval_expiry import reader, observe
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_projection_parts import checkpoint


def caps(t):
    return replace(reader(t)._capabilities, controlled_case_settlement_admission_available=True,
        controlled_case_settlement_available=True, controlled_case_approval_settlement_recovery_available=True)


def protected(t):
    p = t.p
    ids = [p.h.task.id, t.a.id, *([t.b.id] if t.b else [])]
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        facts = []
        for table, condition, identity in ((p.s.h.tasks._tasks, "id=ANY(%s)", ids),
            (p.s.h.tasks._attempts, "task_id=ANY(%s)", ids),
            (p.s.h.tasks._tasks + "_runtime", "binding_id=%s", p.s.binding.binding_id)):
            cur.execute(f"SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text),'[]'::jsonb) AS rows "
                f"FROM {table} t WHERE {condition}", (identity,))
            facts.append(cur.fetchone()["rows"])
    return approval_value_hash(facts)


@pytest.mark.asyncio
async def test_lost_approval_settles_original_assessment_once_with_full_lineage_and_reference_acks(approval_assessment, monkeypatch):
    t, p = approval_assessment, approval_assessment.p
    assessment = await freeze(t)
    await observe(t)
    before, original, native = protected(t), deepcopy(checkpoint(p)), native_originals(p)
    port = reader(t)
    def forbidden(*args, **kwargs):
        raise AssertionError("Approval settlement-only recovery cannot execute or acquire a graph owner")
    monkeypatch.setattr(RuntimeExecutionOwner, "__init__", forbidden)
    monkeypatch.setattr(p.s.h.sessions, "_finalize_runtime_result", forbidden)
    for name in ("claim", "claim_controlled_case", "begin", "finish", "_update_status", "renew_framework_execution"):
        monkeypatch.setattr(p.s.h.tasks, name, forbidden)
    task = await ControlledCaseSettlements(p.s.h.tasks).ensure_recovery(wire(p, t.a.id),
        capabilities=caps(t), controlled_case_reader=port)
    assert task.operation == "case_settle" and task.parent_task_id == t.a.id and task.reference_id == t.a.reference_id
    assert task.status == "queued" and task.attempt_no == 0 and task.attempt_id is None
    service = ControlledCaseSettlementRecovery(p.s.h.tasks, controlled_case_reader=port)
    raw = wire(p, task.id)
    lease = await service.claim(raw, worker_id="approval-settlement-only", capabilities=caps(t))
    assert not hasattr(lease, "owner_epoch") and not hasattr(lease, "controlled_case_lease")
    receipt = await service.complete(lease, capabilities=caps(t))
    result = await p.s.d.runs.get_result(receipt.result_id)
    item = await p.s.d.runs.get_item(p.s.item.id)
    assert receipt.scope == "controlled_case_recovery_settlement_only" and receipt.origin_task_id == t.a.id
    assert receipt.origin_attempt_id == t.a.attempt_id and receipt.assessment_sha256 == assessment.asset_sha256
    assert result.attempt_id == p.s.attempt.id and item.result_id == result.id and result.status == item.status == "passed"
    assert result.model_dump(mode="json", include=set(type(assessment.completion).model_fields)) == assessment.completion.model_dump(mode="json")
    for name in ("checkpoint_key", "checkpoint_version", "checkpoint_payload", "checkpoint_at"):
        assert getattr(checkpoint(p), name) == getattr(original, name)
    assert checkpoint(p).checkpoint_version == 12 and protected(t) == before and native_originals(p) == native
    assert (await p.s.h.tasks.get(t.a.id)).status == "recovery_required"
    assert (await p.s.h.tasks.get(task.id)).status == "completed"
    after = database_digest(p.s)
    readonly = replace(caps(t), controlled_case_settlement_admission_available=False, controlled_case_settlement_available=False,
        controlled_case_approval_settlement_recovery_available=False)
    assert await service.acknowledge(raw, capabilities=readonly) == receipt
    assert await ControlledCaseSettlements(p.s.h.tasks).acknowledge_delivery(wire(p, t.a.id),
        capabilities=readonly, controlled_case_reader=port) == receipt
    assert await service.complete(lease, capabilities=caps(t)) == receipt
    assert (await service.ensure(wire(p, t.a.id), capabilities=readonly)).id == task.id
    assert database_digest(p.s) == after and len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == 1
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest_asyncio.fixture
async def lost_approval(approval_assessment):
    t = approval_assessment
    t.assessment = await freeze(t)
    await observe(t)
    return t


def service(t, *, port=True):
    return ControlledCaseSettlementRecovery(t.p.s.h.tasks, controlled_case_reader=reader(t) if port else None)


async def admitted(t):
    port = service(t)
    task = await port.ensure(wire(t.p, t.a.id), capabilities=caps(t))
    return port, task, wire(t.p, task.id)


async def claimed(t):
    port, task, raw = await admitted(t)
    lease = await port.claim(raw, worker_id="approval-recovery-scoped", capabilities=caps(t))
    return port, raw, lease


@pytest.mark.asyncio
async def test_recovery_settlement_rolls_back_when_last_original_audit_crosses_scoped_lease(lost_approval, monkeypatch):
    t, p = lost_approval, lost_approval.p
    port, raw, lease = await claimed(t)
    fence, append = ControlledCaseRecoverySettlement._fence, p.s.h.store.append_event_in_transaction
    def near_deadline(self, cur, row, captured):
        cur.execute(f"UPDATE {p.s.h.tasks._session_table} SET metadata=jsonb_set(metadata,'{{turn_lease_expires_at}}',"
            "to_jsonb(clock_timestamp()+interval '0.5 seconds')) WHERE id=%s", (p.s.session.id,))
        return fence(self, cur, row, captured)
    def delay_audit(*args, **kwargs):
        result = append(*args, **kwargs)
        if args[2].type == "test_run.case_recovery_settled":
            args[0].execute("SELECT pg_sleep(0.6)")
        return result
    before = database_digest(p.s)
    with monkeypatch.context() as patch:
        patch.setattr(ControlledCaseRecoverySettlement, "_fence", near_deadline)
        patch.setattr(p.s.h.store, "append_event_in_transaction", delay_audit)
        with pytest.raises(ContinuationLeaseLostError):
            await port.complete(lease, capabilities=caps(t))
    assert database_digest(p.s) == before and (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    receipt = await port.complete(lease, capabilities=caps(t))
    assert await port.acknowledge(raw, capabilities=caps(t)) == receipt


def test_approval_recovery_writer_is_default_off_and_not_the_normal_settlement_writer():
    value = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    assert not value.controlled_case_approval_settlement_recovery_available
    assert not value.controlled_case_approval_settlement_available and value.controlled_case_checkpoint_max_version == 14


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["approval_writer", "admission_writer", "missing_port", "checkpoint_reader", "admission_reader"])
async def test_approval_recovery_admission_requires_compatible_explicit_scope(lost_approval, change):
    t, p = lost_approval, lost_approval.p
    changes = {"approval_writer": {"controlled_case_approval_settlement_recovery_available": False},
        "admission_writer": {"controlled_case_settlement_admission_available": False},
        "checkpoint_reader": {"controlled_case_checkpoint_max_version": 11},
        "admission_reader": {"controlled_case_settlement_max_version": 0}, "missing_port": {}}
    before = database_digest(p.s)
    with pytest.raises((TaskDeferred, RuntimeError)):
        await service(t, port=change != "missing_port").ensure(wire(p, t.a.id), capabilities=replace(caps(t), **changes[change]))
    assert database_digest(p.s) == before and protected(t)


@pytest.mark.asyncio
async def test_approval_recovery_readers_do_not_observe_expiry_or_prepare_assessment(approval_assessment):
    t, p = approval_assessment, approval_assessment.p
    before = database_digest(p.s)
    with pytest.raises(RuntimeError, match="assessment is missing"):
        await service(t).ensure(wire(p, t.a.id), capabilities=caps(t))
    assert database_digest(p.s) == before
    await freeze(t)
    before = database_digest(p.s)
    with pytest.raises(RuntimeError, match="not an expired execution original"):
        await service(t).ensure(wire(p, t.a.id), capabilities=caps(t))
    assert database_digest(p.s) == before and (await p.s.h.tasks.get(t.a.id)).status == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["approval_writer", "settlement_writer", "missing_port", "old_reader"])
async def test_scoped_claim_and_complete_cannot_borrow_normal_approval_settlement_authority(lost_approval, change):
    t, p = lost_approval, lost_approval.p
    port, raw, lease = await claimed(t)
    changes = {"approval_writer": {"controlled_case_approval_settlement_recovery_available": False},
        "settlement_writer": {"controlled_case_settlement_available": False},
        "old_reader": {"controlled_case_checkpoint_max_version": 11}, "missing_port": {}}
    denied = replace(caps(t), controlled_case_approval_settlement_available=True, **changes[change])
    target = service(t, port=False) if change == "missing_port" else port
    before = database_digest(p.s)
    for operation in (target.claim(raw, worker_id="must-not-borrow", capabilities=denied),
        target.complete(lease, capabilities=denied)):
        with pytest.raises((RuntimeError, TaskDeferred)):
            await operation
    assert database_digest(p.s) == before and len(p.requests) == 2


@pytest.mark.asyncio
async def test_concurrent_admission_claim_and_complete_keep_one_approval_settlement(lost_approval):
    t, p = lost_approval, lost_approval.p
    port = service(t)
    before = protected(t)
    tasks = await asyncio.gather(*(port.ensure(wire(p, t.a.id), capabilities=caps(t)) for _ in range(2)))
    assert tasks[0] == tasks[1]
    raw = wire(p, tasks[0].id)
    leases = await asyncio.gather(*(port.claim(raw, worker_id=f"approval-settlement-{i}", capabilities=caps(t))
        for i in range(2)), return_exceptions=True)
    winners = [value for value in leases if not isinstance(value, Exception)]
    assert len(winners) == 1 and sum(isinstance(value, TaskDeferred) for value in leases) == 1
    receipts = await asyncio.gather(*(port.complete(winners[0], capabilities=caps(t)) for _ in range(2)))
    assert receipts[0] == receipts[1] and protected(t) == before
    assert len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == 1
    events = await p.s.h.store.list_events(p.s.session.id)
    assert len([e for e in events if e.type == "test_run.case_settlement_admitted"]) == 1
    assert len([e for e in events if e.type == "test_run.case_recovery_settled"]) == 1
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
async def test_expired_recovery_attempt_only_reclaims_the_scoped_task_without_changing_approval_owner(lost_approval):
    t, p = lost_approval, lost_approval.p
    port, raw, old = await claimed(t)
    original = protected(t)
    assert await port.renew(old, lease_seconds=120, capabilities=caps(t))
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {p.s.h.tasks._session_table} SET metadata=jsonb_set(metadata,'{{turn_lease_expires_at}}',"
            "to_jsonb(clock_timestamp()-interval '1 second')) WHERE id=%s", (p.s.session.id,))
    before = database_digest(p.s)
    with pytest.raises(ContinuationLeaseLostError):
        await port.complete(old, capabilities=caps(t))
    assert database_digest(p.s) == before
    new = await port.claim(raw, worker_id="replacement-scoped-approval", capabilities=caps(t))
    assert new.attempt_no == old.attempt_no + 1 and new.attempt_id != old.attempt_id
    before = database_digest(p.s)
    with pytest.raises(ContinuationLeaseLostError):
        await port.complete(old, capabilities=caps(t))
    assert database_digest(p.s) == before and protected(t) == original
    receipt = await port.complete(new, capabilities=caps(t))
    assert await port.acknowledge(raw, capabilities=caps(t)) == receipt and protected(t) == original
    with pytest.raises((RuntimeError, TaskDeferred)):
        await port.claim(raw, worker_id="never-reclaim-terminal", capabilities=caps(t))


@pytest.mark.asyncio
async def test_resource_deferral_uses_only_a_new_scoped_attempt(lost_approval):
    t, p = lost_approval, lost_approval.p
    port, raw, old = await claimed(t)
    original = protected(t)
    assert await port.defer(old, reason="isolated approval settlement resource busy", capabilities=caps(t))
    assert (await p.s.h.tasks.get(old.task_id)).status == "waiting_resource"
    new = await port.claim(raw, worker_id="after-scoped-resource-wait", capabilities=caps(t))
    assert new.attempt_no == old.attempt_no + 1 and protected(t) == original
    receipt = await port.complete(new, capabilities=caps(t))
    assert await port.acknowledge(raw, capabilities=caps(t)) == receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["admission", "session", "result", "task", "clear_lease", "audit", "ack_loss", "cancel_waiter"])
async def test_real_approval_recovery_transactions_keep_atomic_writes_and_unknown_ack_boundaries(lost_approval, monkeypatch, window):
    t, p = lost_approval, lost_approval.p
    port = service(t)
    if window != "admission":
        port, raw, lease = await claimed(t)
    append = p.s.h.store.append_event_in_transaction
    transaction = ControlledCaseRecoverySettlement._transaction
    entered, release, finished = Event(), Event(), Event()
    def fail_after(function):
        def write(*args, **kwargs):
            value = function(*args, **kwargs)
            raise RuntimeError("isolated approval recovery transaction rollback")
        return write
    def audit(*args, **kwargs):
        value = append(*args, **kwargs)
        if args[2].type == ("test_run.case_settlement_admitted" if window == "admission" else "test_run.case_recovery_settled"):
            if window in {"admission", "audit"}:
                raise RuntimeError("isolated approval recovery transaction rollback")
            if window == "cancel_waiter":
                entered.set()
                assert release.wait(60)
        return value
    def tracked(self, *args, **kwargs):
        try:
            value = transaction(self, *args, **kwargs)
            if window == "ack_loss":
                raise RuntimeError("isolated approval recovery unknown ACK")
            return value
        finally:
            finished.set()
    before, original = database_digest(p.s), protected(t)
    with monkeypatch.context() as patch:
        patch.setattr(p.s.h.store, "append_event_in_transaction", audit)
        if window != "admission":
            patch.setattr(ControlledCaseRecoverySettlement, "_transaction", tracked)
        if window == "result":
            patch.setattr(type(p.s.d.runs), "_complete_locked_item_in_transaction", fail_after(type(p.s.d.runs)._complete_locked_item_in_transaction))
        elif window in {"session", "task", "clear_lease"}:
            name = {"session": "_confirm_application_settlement", "task": "_update_task_status", "clear_lease": "_clear_lease"}[window]
            patch.setattr(p.s.h.tasks, name, fail_after(getattr(p.s.h.tasks, name)))
        operation = asyncio.create_task(port.ensure(wire(p, t.a.id), capabilities=caps(t)) if window == "admission"
            else port.complete(lease, capabilities=caps(t)))
        if window == "cancel_waiter":
            try:
                assert await asyncio.to_thread(entered.wait, 60)
                operation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await operation
            finally:
                release.set()
                assert await asyncio.to_thread(finished.wait, 60)
        else:
            with pytest.raises(RuntimeError, match="isolated approval recovery"):
                await operation
    if window not in {"ack_loss", "cancel_waiter"}:
        assert database_digest(p.s) == before
    if window == "admission":
        port, raw, lease = await claimed(t)
    receipt = await port.complete(lease, capabilities=caps(t))
    assert await port.acknowledge(raw, capabilities=caps(t)) == receipt
    assert protected(t) == original and len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == 1
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["origin_outbox", "decision", "parent_return", "origin_owner", "artifact", "assessment", "result", "audit"])
async def test_recovered_approval_ack_rejects_original_drift_without_repair(lost_approval, changed):
    import json
    t, p = lost_approval, lost_approval.p
    port, raw, lease = await claimed(t)
    receipt = await port.complete(lease, capabilities=caps(t))
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if changed == "origin_outbox":
            cur.execute(f"UPDATE {p.h.settings.database.postgres_task_outbox_table} SET stream='foreign' WHERE event_key=%s", ("agent_turn:" + t.a.id,))
        elif changed == "decision":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks}_decision SET applied_at=NULL WHERE approval_id=%s", (t.a.reference_id,))
        elif changed == "parent_return":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET result_payload=NULL WHERE id=%s", (t.b.id,))
        elif changed == "origin_owner":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks}_runtime SET owner_epoch=owner_epoch+1 WHERE binding_id=%s", (p.s.binding.binding_id,))
        elif changed == "artifact":
            cur.execute(f"UPDATE {p.h.settings.database.postgres_tool_artifact_table} SET content_text='foreign' WHERE tool_job_id=%s", (p.effects[0][2],))
        elif changed == "assessment":
            saved = checkpoint(p)
            payload = deepcopy(saved.checkpoint_payload)
            value = payload["assessment"]
            value["completion"]["summary"] = "foreign approval assessment"
            value["asset_sha256"] = approval_value_hash({key: value for key, value in value.items() if key != "asset_sha256"})
            p.s.d.runs._write_attempt(cur, saved.model_copy(update={"checkpoint_payload": payload}))
        elif changed == "result":
            cur.execute(f"UPDATE {p.s.d.runs._result_table} SET record=jsonb_set(record,'{{summary}}',%s::jsonb) WHERE id=%s", (json.dumps("foreign recovered result"), receipt.result_id))
        else:
            cur.execute(f"DELETE FROM {p.h.settings.database.postgres_event_table} WHERE type='test_run.case_recovery_settled'")
    before = database_digest(p.s)
    for operation in (port.acknowledge(raw, capabilities=caps(t)), port.ensure(wire(p, t.a.id), capabilities=caps(t)),
        ControlledCaseSettlements(p.s.h.tasks).acknowledge_delivery(wire(p, t.a.id), capabilities=caps(t), controlled_case_reader=reader(t))):
        with pytest.raises((RuntimeError, ValueError, TaskDeferred)):
            await operation
    assert database_digest(p.s) == before and len(p.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_assessment_ready", [{"receipt": "false_actual"}, {"receipt": "empty_checks"}], indirect=True)
async def test_approval_recovery_keeps_failed_or_blocked_original_verdict(lost_approval):
    t = lost_approval
    port, raw, lease = await claimed(t)
    receipt = await port.complete(lease, capabilities=caps(t))
    result = await t.p.s.d.runs.get_result(receipt.result_id)
    assert result.status == t.assessment.completion.status == ("failed" if t.options["receipt"] == "false_actual" else "blocked")
    assert await port.acknowledge(raw, capabilities=caps(t)) == receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_single_schema7_approval_has_the_same_recovery_protocol(lost_approval):
    t = lost_approval
    port, raw, lease = await claimed(t)
    receipt = await port.complete(lease, capabilities=caps(t))
    assert await port.acknowledge(raw, capabilities=caps(t)) == receipt
    assert checkpoint(t.p).checkpoint_payload["approval_history"]["schema_version"] == 7


@pytest.mark.asyncio
async def test_real_redis_worker_uses_configured_approval_recovery_port_then_only_acks_duplicates(lost_approval, monkeypatch):
    from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
    from src.runtime.redis_task_worker import RedisTaskWorker
    from tests.test_controlled_case_settlement_dispatch import queue_for

    t, p = lost_approval, lost_approval.p
    port, task, raw = await admitted(t)
    dispatcher = AgentTaskDispatcher(p.h.settings, p.s.h.tasks, p.s.h.sessions, p.s.h.resources,
        framework_capabilities=caps(t), controlled_case_settlements=port)
    def forbidden(*args, **kwargs):
        raise AssertionError("Approval recovery dispatcher must not run the original graph or finalizer")
    monkeypatch.setattr(RuntimeExecutionOwner, "__init__", forbidden)
    monkeypatch.setattr(p.s.h.sessions, "_finalize_runtime_result", forbidden)
    queue = await queue_for(p, raw)
    async def handle(delivery):
        await dispatcher.handle_v2(delivery, worker_id="approval-recovery-redis")
    worker = RedisTaskWorker(queue, consumer="approval-recovery-redis", handler=handle, block_ms=0,
        task_timeout_seconds=120)
    assert await worker.run_once() == 1
    receipt = await port.acknowledge(raw, capabilities=caps(t))
    assert (await p.s.d.runs.get_item(p.s.item.id)).result_id == receipt.result_id
    assert (await p.s.h.redis.xpending(queue.stream, queue.group))["pending"] == 0
    before = database_digest(p.s)
    await queue.enqueue(raw)
    assert await worker.run_once() == 1 and database_digest(p.s) == before
    assert await p.s.h.resources.list_active() == [] and len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
async def test_settlement_materials_resolve_history_once_in_the_same_locked_transaction(lost_approval, monkeypatch):
    from src.runtime.controlled_case_result_reader import ControlledCaseResultReader

    t, p = lost_approval, lost_approval.p
    port = reader(t)
    before = database_digest(p.s)
    calls = []
    original = ControlledCaseResultReader.original_input_in_transaction
    def measured(self, cur, owner, locked, task):
        calls.append((cur, owner, locked, task))
        return original(self, cur, owner, locked, task)
    monkeypatch.setattr(ControlledCaseResultReader, 'original_input_in_transaction', measured)
    loaded = await ControlledCaseSettlements(p.s.h.tasks).read_expired_assessment(wire(p, t.a.id),
        capabilities=port._capabilities, controlled_case_reader=port)
    assert loaded == t.assessment and database_digest(p.s) == before
    assert len(p.requests) == 2 and len(p.effects) == 1
    assert len(calls) == 1, 'One locked material read resolved the same immutable approval history more than once'


@pytest.mark.asyncio
async def test_scoped_completion_reads_originals_once_and_verifies_actual_terminal_rows(lost_approval, monkeypatch):
    t, p = lost_approval, lost_approval.p
    port, raw, lease = await claimed(t)
    reads, terminals = [], []
    read = port._read_source
    terminal = ControlledCaseRecoverySettlement._terminal_materials
    def read_source(cur, *args, **kwargs):
        reads.append(cur)
        return read(cur, *args, **kwargs)
    def actual_terminal(self, cur, source, asset, row, proof, result_id):
        terminals.append((cur, source.locked.item.result_id, source.locked.item.status,
            source.locked.attempt.status, row['status'], result_id))
        return terminal(self, cur, source, asset, row, proof, result_id)
    monkeypatch.setattr(port, '_read_source', read_source)
    monkeypatch.setattr(ControlledCaseRecoverySettlement, '_terminal_materials', actual_terminal)
    before = protected(t)
    receipt = await port.complete(lease, capabilities=caps(t))
    assert len(terminals) == 1
    assert terminals[0][1:] == (receipt.result_id, t.assessment.completion.status,
        t.assessment.completion.status, 'completed', receipt.result_id)
    assert protected(t) == before and len(p.requests) == 2 and len(p.effects) == 1
    assert reads == [terminals[0][0]], 'One locked completion rebuilt its complete historical source after its own writes'
    assert await port.acknowledge(raw, capabilities=caps(t)) == receipt


@pytest.mark.asyncio
@pytest.mark.parametrize('changed', ['checkpoint', 'task_envelope', 'case_lease'])
async def test_post_write_terminal_refresh_rejects_changed_originals_atomically(lost_approval, monkeypatch, changed):
    t, p = lost_approval, lost_approval.p
    port, raw, lease = await claimed(t)
    target = type(p.s.d.runs)
    complete = target._complete_locked_item_in_transaction
    def changed_after_write(store, cur, *args, **kwargs):
        result = complete(store, cur, *args, **kwargs)
        if changed == 'task_envelope':
            cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET input_hash=%s WHERE id=%s", ('b' * 64, lease.task_id))
        else:
            attempt = store._get_attempt_by_id(cur, p.s.attempt.id)
            if changed == 'checkpoint':
                payload = deepcopy(attempt.checkpoint_payload)
                payload['assessment']['completion']['summary'] = 'changed inside original settlement transaction'
                attempt = attempt.model_copy(update={'checkpoint_payload': payload})
            else:
                attempt = attempt.model_copy(update={'worker_id': 'foreign-terminal-writer'})
            store._write_attempt(cur, attempt)
        return result
    before = database_digest(p.s)
    with monkeypatch.context() as patch:
        patch.setattr(target, '_complete_locked_item_in_transaction', changed_after_write)
        with pytest.raises((RuntimeError, ValueError)):
            await port.complete(lease, capabilities=caps(t))
    assert database_digest(p.s) == before and len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
async def test_recovery_reader_factory_uses_each_delivery_snapshot_without_changing_shared_readers(lost_approval, monkeypatch):
    from src.runtime.controlled_case_result_reader import ControlledCaseResultReader

    t, p = lost_approval, lost_approval.p
    source = reader(t)
    writer = caps(t)
    observed = []
    def factory(*, capabilities):
        original = ControlledCaseResultReader(p.s.h.tasks, approval_continuations=source._approval_continuations,
            capabilities=capabilities)
        observed.append((capabilities, original))
        return original
    service = ControlledCaseSettlementRecovery(p.s.h.tasks, controlled_case_reader_factory=factory)
    original = protected(t)
    def forbidden(*args, **kwargs):
        raise AssertionError("Historical composition cannot acquire a graph owner or execute a producer")
    monkeypatch.setattr(RuntimeExecutionOwner, "__init__", forbidden)
    for name in ("claim_controlled_case", "begin", "finish"):
        monkeypatch.setattr(p.s.h.tasks, name, forbidden)
    admission = await service.ensure(wire(p, t.a.id), capabilities=writer)
    raw = wire(p, admission.id)
    lease = await service.claim(raw, worker_id="delivery-scoped-reader", capabilities=writer)
    receipt = await service.complete(lease, capabilities=writer)
    assert observed and all(selected is writer and port._capabilities is writer for selected, port in observed)
    assert len({id(port) for _, port in observed}) == len(observed)
    assert protected(t) == original
    readonly = replace(writer, controlled_case_approval_result_available=False,
        controlled_case_approval_settlement_available=False, controlled_case_settlement_available=False,
        controlled_case_settlement_admission_available=False, controlled_case_approval_settlement_recovery_available=False)
    observed.clear()
    before = database_digest(p.s)
    assert await service.acknowledge(raw, capabilities=readonly) == receipt
    assert observed and all(selected is readonly and port._capabilities is readonly for selected, port in observed)
    assert source._capabilities is not readonly and source._capabilities.controlled_case_approval_result_available
    with pytest.raises(TaskDeferred):
        await service.acknowledge(raw, capabilities=replace(readonly, controlled_case_checkpoint_max_version=7))
    assert database_digest(p.s) == before and protected(t) == original
    assert len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == 1
    assert len(p.requests) == 2 and len(p.effects) == 1
