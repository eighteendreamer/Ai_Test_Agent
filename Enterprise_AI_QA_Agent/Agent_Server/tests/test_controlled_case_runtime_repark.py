"""Returned Runtime composes existing progress and atomic sibling parking."""
from copy import deepcopy
from dataclasses import replace
import asyncio
from threading import Event

import pytest

from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.execution_context import current_framework_owner, current_graph_event_sink, framework_owner_scope
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
from src.runtime.store import ContinuationLeaseLostError
from src.runtime.task_deferred import TaskDeferred
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_runtime import owned, ports
from tests.test_controlled_case_approval_repark import implementation as reparks, repark_caps
from tests.test_controlled_case_approval_progress import implementation as progress
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_approval_busy_submission import decide_a
from tests.test_controlled_case_approval_claim import implementation as continuations
from tests.test_controlled_case_approval_result import result_caps
from tests.test_controlled_case_approval_wait import implementation as waits, facts


def composed(p, *, caps=None):
    service = reparks(p)
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime, approval_wait_service=waits(p),
        approval_repark_service=service)
    _, worker = ports(p, caps=caps or repark_caps())
    return runtime, worker, service


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_runtime_parks_remaining_original_sibling_after_event_drain(pending_formal, monkeypatch, decision):
    p = pending_formal
    root, b = await owned(p, decision)
    a = await decide_a(p, root)
    predecessor = await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(a.id)
    ledger = await p.s.calls.snapshot(p.s.binding)
    service = reparks(p)
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime, approval_wait_service=waits(p),
        approval_repark_service=service)
    _, worker = ports(p, caps=repark_caps())
    seen = []
    original = service.park_returned

    async def observed(task, **kwargs):
        seen.append((current_framework_owner(), current_graph_event_sink()))
        return await original(task, **kwargs)

    monkeypatch.setattr(service, "park_returned", observed)
    result = await runtime.execute(b, executor=worker, resource_id="runtime-sibling-parking", fencing_token=2)
    receipt = result.approval_repark_receipt
    assert receipt is not None and receipt.scope == "controlled_case_atomic_approval_repark_only"
    assert receipt.task_id == b.id and receipt.attempt_id == b.attempt_id
    assert receipt.origin_task_id == p.h.task.id and receipt.parent_wait_sha256 == b.input[
        "controlled_case_approval_admission"]["wait_sha256"]
    assert [entry.approval_id for entry in receipt.batch] == [a.reference_id]
    assert seen == [(b.runtime_owner, None)]
    assert result.approval_wait_receipt is result.settlement_receipt is result.runtime_result is None
    stored = await p.s.h.tasks.get(b.id)
    assert stored.status == "completed" and stored.result_status == "waiting_approval"
    assert predecessor == (await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(a.id))
    session = await p.h.store.get_session(p.s.session.id)
    assert session.status == "waiting_approval" and session.metadata["pending_turn"][
        "controlled_case_wait_sha256"] == receipt.receipt_sha256
    assert "turn_lease_token" not in session.metadata
    detail = await p.s.d.runs.get_run(p.s.item.run_id)
    assert detail.results == [] and (await p.s.d.runs.get_item(p.s.item.id)).status == "waiting_approval"
    saved = await progress(p).read(wire(p, b.id), capabilities=repark_caps())
    assert saved.state == result.state and saved.state["tool_messages"][1]["content"]
    assert receipt.state_asset_sha256 == saved.asset_sha256
    assert await p.s.calls.snapshot(p.s.binding) == ledger
    assert len(p.requests) == 1 and len(p.effects) == (decision == "approved")
    before = facts(p), native_originals(p)
    assert await service.acknowledge_delivery(wire(p, b.id), capabilities=repark_caps()) == receipt
    assert before == (facts(p), native_originals(p))
    assert await waits(p).read_state(wire(p, p.h.task.id), capabilities=repark_caps()) == root


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["port", "writer"])
async def test_optional_runtime_repark_does_not_enable_writers_or_change_manual_path(pending_formal, monkeypatch, missing):
    p = pending_formal
    _, b = await owned(p)
    runtime, worker, service = composed(p,
        caps=replace(repark_caps(), controlled_case_approval_repark_available=missing != "writer"))
    if missing == "port":
        runtime, _ = ports(p)
    def forbidden(*args, **kwargs):
        raise AssertionError("Optional composition cannot enable a parking writer")
    monkeypatch.setattr(service, "park_returned", forbidden)
    before = deepcopy((await p.s.d.runs.get_run(p.s.item.run_id)).attempts)
    result = await runtime.execute(b, executor=worker, resource_id="manual-sibling-parking", fencing_token=2)
    assert result.approval_repark_receipt is None
    assert (await p.s.h.tasks.get(b.id)).status == "running"
    after = (await p.s.d.runs.get_run(p.s.item.run_id)).attempts
    assert [a.checkpoint_payload for a in after] == [a.checkpoint_payload for a in before]
    assert len(p.requests) == len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change,reason", [
    ({"controlled_case_approval_progress_available": False}, "progress_writer_unavailable"),
    ({"controlled_case_checkpoint_max_version": 7}, "checkpoint_format_unavailable"),
    ({"controlled_case_approval_repark_max_version": 0}, "repark_format_unavailable"),
])
async def test_enabled_runtime_parking_requires_all_original_ports_before_begin(pending_formal, monkeypatch, change, reason):
    p = pending_formal
    _, b = await owned(p)
    runtime, worker, _ = composed(p, caps=replace(repark_caps(), **change))
    def forbidden(*args, **kwargs):
        raise AssertionError("Incomplete parking composition reached begin or native execution")
    monkeypatch.setattr(worker, "execute", forbidden)
    before = facts(p), native_originals(p)
    with pytest.raises(TaskDeferred, match=reason):
        await runtime.execute(b, executor=worker, resource_id="unavailable-parking", fencing_token=2)
    assert before == (facts(p), native_originals(p))
    assert (await p.s.h.tasks.get(b.id)).status == "claimed" and len(p.requests) == 1 and p.effects == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["progress_reply", "repark_rollback", "repark_reply"])
async def test_runtime_partial_parking_never_replays_graph_and_only_reuses_original_material(pending_formal, monkeypatch, failure):
    p = pending_formal
    root, b = await owned(p)
    runtime, worker, service = composed(p)
    predecessor = await p.s.h.tasks.get(p.h.task.id)
    original_retain, original_repark = service._progress.retain, service._repark
    append = p.h.store.append_event_in_transaction
    invoked = []
    invoke = p.h.adapter.execute_frozen

    async def once(*args, **kwargs):
        invoked.append(True)
        return await invoke(*args, **kwargs)

    async def retain_reply(*args, **kwargs):
        await original_retain(*args, **kwargs)
        raise RuntimeError("isolated retained progress reply loss")

    def repark_reply(*args, **kwargs):
        original_repark(*args, **kwargs)
        raise RuntimeError("isolated committed repark reply loss")

    def rollback(*args, **kwargs):
        result = append(*args, **kwargs)
        if args[2].type == "test_run.case_approval_reparked":
            raise RuntimeError("isolated repark rollback")
        return result

    monkeypatch.setattr(p.h.adapter, "execute_frozen", once)
    with monkeypatch.context() as patch:
        if failure == "progress_reply":
            patch.setattr(service._progress, "retain", retain_reply)
        elif failure == "repark_reply":
            patch.setattr(service, "_repark", repark_reply)
        else:
            patch.setattr(p.h.store, "append_event_in_transaction", rollback)
        with pytest.raises(RuntimeError, match="isolated"):
            await runtime.execute(b, executor=worker, resource_id="uncertain-parking", fencing_token=2)
    stored = await p.s.h.tasks.get(b.id)
    committed = failure == "repark_reply"
    assert stored.status == ("completed" if committed else "running")
    asset = await progress(p).read(wire(p, b.id), capabilities=repark_caps())
    assert asset.admission.task_id == b.id and asset.state["pending_approvals"]
    assert (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    if committed:
        # A lost reply after commit is ACK-only, not a retry of retention/park.
        receipt = await service.acknowledge_delivery(wire(p, b.id),
            capabilities=replace(repark_caps(), controlled_case_approval_repark_available=False,
                controlled_case_approval_progress_available=False))
    else:
        # Explicitly finish only the original persisted material; no graph call.
        with framework_owner_scope(b.runtime_owner):
            receipt = await service.park_returned(b, event_log=asset.state["event_log"], capabilities=repark_caps())
    assert receipt.state_asset_sha256 == asset.asset_sha256
    before = facts(p), native_originals(p)
    with pytest.raises(ContinuationLeaseLostError):
        await runtime.execute(b, executor=worker, resource_id="never-replay-parking", fencing_token=3)
    assert before == (facts(p), native_originals(p))
    assert await p.s.h.tasks.get(p.h.task.id) == predecessor
    assert await waits(p).read_state(wire(p, p.h.task.id), capabilities=repark_caps()) == root
    assert invoked == [True] and len(p.requests) == len(p.effects) == 1
    events = await p.h.store.list_events(p.s.session.id)
    for name in ("test_run.case_approval_progress_retained", "test_run.case_approval_reparked"):
        assert len([e for e in events if e.type == name]) == 1


@pytest.mark.asyncio
async def test_cancelled_runtime_waiter_does_not_prove_repark_sql_stopped(pending_formal, monkeypatch):
    p = pending_formal
    _, b = await owned(p)
    runtime, worker, service = composed(p)
    entered, release, finished = Event(), Event(), Event()
    append, repark = p.h.store.append_event_in_transaction, service._repark
    def gate(*args, **kwargs):
        result = append(*args, **kwargs)
        if args[2].type == "test_run.case_approval_reparked":
            entered.set()
            assert release.wait(30), "Runtime repark SQL gate timed out"
        return result
    def transaction(*args, **kwargs):
        try:
            return repark(*args, **kwargs)
        finally:
            finished.set()
    monkeypatch.setattr(p.h.store, "append_event_in_transaction", gate)
    monkeypatch.setattr(service, "_repark", transaction)
    running = asyncio.create_task(runtime.execute(b, executor=worker, resource_id="cancel-parking", fencing_token=2))
    try:
        assert await asyncio.to_thread(entered.wait, 15)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        assert not finished.is_set()
    finally:
        release.set()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        if entered.is_set():
            assert await asyncio.to_thread(finished.wait, 15)
    # Join the actual Session lock, not just a thread's finally gate.
    def join_sql():
        with postgres_connect(p.h.settings) as connection, connection.cursor() as cur:
            p.s.h.tasks._lock_session(cur, p.s.session.id)
    await asyncio.to_thread(join_sql)
    assert (await p.s.h.tasks.get(b.id)).status == "completed"
    before = facts(p), native_originals(p)
    receipt = await service.acknowledge_delivery(wire(p, b.id), capabilities=repark_caps())
    assert receipt.task_id == b.id and before == (facts(p), native_originals(p))
    assert len(p.requests) == len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_new_native_batch_cannot_borrow_runtime_sibling_parking(pending_formal, monkeypatch):
    from tests import test_framework_chat_models as provider
    p = pending_formal
    root, task = await owned(p, path="a.py")
    reply = provider._tool_reply("openai_chat_completions")
    call, = reply["choices"][0]["message"]["tool_calls"]
    call["id"], call["function"]["arguments"] = "C", '{"path":"c.py"}'
    monkeypatch.setattr(provider, "_reply", lambda transport: reply)
    runtime, worker, service = composed(p)
    calls = []
    async def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError("New native batch borrowed original sibling parking")
    monkeypatch.setattr(service, "park_returned", forbidden)
    with pytest.raises(FrameworkApprovalRecoveryRequired, match="new native approval batch requires successor parking"):
        await runtime.execute(task, executor=worker, resource_id="different-batch", fencing_token=2)
    assert calls == [] and len(p.requests) == 2 and len(p.effects) == 1
    assert (await p.s.h.tasks.get(task.id)).status == "running"
    assert await waits(p).read_state(wire(p, p.h.task.id), capabilities=repark_caps()) == root
    assert (await p.s.d.runs.get_run(p.s.item.run_id)).results == []


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_automatic_runtime_parking_preserves_queued_sibling_until_original_terminal_result(pending_formal, decision):
    p = pending_formal
    root, b = await owned(p, decision)
    a = await decide_a(p, root)
    caps = replace(result_caps(), controlled_case_approval_repark_available=True)
    runtime, worker, _ = composed(p, caps=caps)
    first = await runtime.execute(b, executor=worker, resource_id="serial-b-repark", fencing_token=2)
    before = await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(b.id)
    parent = await progress(p).read(wire(p, b.id), capabilities=caps)
    a = await continuations(p).claim(wire(p, a.id), worker_id="serial-after-runtime-park", capabilities=caps)
    assert a.input["controlled_case_approval_admission"]["wait_sha256"] == first.approval_repark_receipt.parent_wait_sha256
    last = await runtime.execute(a, executor=worker, resource_id="serial-a-terminal", fencing_token=3)
    assert last.graph_outcome.native_terminal is not None and last.graph_outcome.native_interrupts == []
    assert last.approval_repark_receipt is last.approval_wait_receipt is last.settlement_receipt is None
    assert last.result_asset is not None and last.result_asset.task_id == a.id
    # Persisted parent and terminal asset use the same JSON representation;
    # compare complete records, including dates, rather than datetime vs str.
    terminal = last.result_asset.model_dump(mode="json")["runtime_result"]["state"]
    original = parent.model_dump(mode="json")["state"]
    assert terminal["tool_results"][1] == original["tool_results"][1]
    assert terminal["tool_messages"][1] == original["tool_messages"][1]
    assert terminal["event_log"][:len(original["event_log"])] == original["event_log"]
    assert before == (await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(b.id))
    assert (await p.s.h.tasks.get(a.id)).status == "running"
    assert (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    assert len(p.requests) == 2 and len(p.effects) == 1 + (decision == "approved")
