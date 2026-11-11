"""Dedicated formal approvals use the existing case Dispatcher and owner loop."""
from dataclasses import replace
import asyncio
from copy import deepcopy
import json

import pytest

from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.runtime.controlled_case_assessment import ControlledCaseAssessments
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.runtime.redis_task_worker import RedisTaskWorker
from src.schemas.session import ApprovalDecisionRequest
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_state import park_state
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_approval_submission import implementation as submissions
from tests.test_controlled_case_approval_wait import implementation as waits, facts
from tests.test_controlled_case_approval_repark import implementation as reparks
from tests.test_controlled_case_approval_generation import generation_caps
from tests.test_controlled_case_approval_runtime import ports
from tests.test_controlled_case_settlement_dispatch import queue_for
from tests.test_controlled_case_approval_assessment import approval_assessment_ready, approval_assessment, freeze
from tests.test_controlled_case_approval_recovery import caps as recovery_caps, service as recovery_service
from tests.test_controlled_case_approval_runtime import expire_lease
from tests.test_controlled_case_admission import database_digest
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.runtime_binding import RuntimeExecutionOwner


def dispatch_caps():
    return replace(generation_caps(), controlled_case_available=True,
        controlled_case_approval_finalization_available=True, controlled_case_approval_assessment_available=True,
        controlled_case_approval_settlement_available=True)


def compose(p, *, caps=None):
    caps = caps or dispatch_caps()
    _, executor = ports(p, caps=caps)
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime, session_service=p.s.h.sessions,
        assessment_service=ControlledCaseAssessments(p.s.h.tasks), settlement_service=ControlledCaseSettlements(p.s.h.tasks),
        executor=executor, approval_wait_service=waits(p), approval_repark_service=reparks(p))
    dispatcher = AgentTaskDispatcher(p.h.settings, p.s.h.tasks, p.s.h.sessions, p.s.h.resources,
        framework_capabilities=caps, controlled_case_runtime=runtime)
    return dispatcher, runtime


def worker(p, queue, dispatcher, name='formal-approval-dispatch'):
    return RedisTaskWorker(queue, consumer=name, handler=lambda item: dispatcher.handle_v2(item, worker_id=name),
        block_ms=0, reclaim_idle_ms=300, task_timeout_seconds=60)


async def queued_b(p, *, path='b.py'):
    await park_state(p)
    root = await waits(p).read_state(wire(p, p.h.task.id), capabilities=dispatch_caps())
    selected = next(r['approval_id'] for r in root.state['tool_results'] if r['input']['path'] == path)
    b = await submissions(p).submit(wire(p, p.h.task.id), selected,
        ApprovalDecisionRequest(decision='approved'), capabilities=dispatch_caps())
    return root, b, wire(p, b.id)


@pytest.mark.asyncio
async def test_actual_dispatcher_parks_b_once_then_acks_duplicate_without_execution(pending_formal, monkeypatch):
    p = pending_formal
    root, b, raw = await queued_b(p)
    queue = await queue_for(p, raw)
    dispatcher, runtime = compose(p)
    assert await worker(p, queue, dispatcher).run_once() == 1
    stored = await p.s.h.tasks.get(b.id)
    assert stored.status == 'completed' and stored.result_status == 'waiting_approval' and stored.attempt_no == 1
    parked = await reparks(p).acknowledge_delivery(raw, capabilities=dispatch_caps())
    assert parked.task_id == b.id and len(parked.batch) == 1
    assert len(p.requests) == len(p.effects) == 1
    assert (await p.s.h.redis.xpending(queue.stream, queue.group))['pending'] == 0
    assert await p.s.h.resources.list_active() == []
    before = facts(p), native_originals(p)
    def forbidden(*args, **kwargs):
        raise AssertionError('Terminal approval delivery cannot execute, claim or acquire authority')
    from src.schemas.runtime_binding import RuntimeExecutionOwner

    monkeypatch.setattr(RuntimeExecutionOwner, '__init__', forbidden)
    monkeypatch.setattr(p.s.h.resources, 'acquire', forbidden)
    monkeypatch.setattr(runtime._executor, 'execute', forbidden)
    runtime._executor = None
    dispatcher.set_framework_capabilities(replace(dispatch_caps(), controlled_case_approval_claim_available=False,
        controlled_case_approval_generation_available=False, controlled_case_approval_repark_available=False))
    await queue.enqueue(raw)
    assert await worker(p, queue, dispatcher, name='receipt-only-approval-dispatch').run_once() == 1
    assert before == (facts(p), native_originals(p)) and len(p.requests) == len(p.effects) == 1


@pytest.mark.asyncio
async def test_approval_resource_wait_keeps_original_parked_owners_until_admission(pending_formal):
    p = pending_formal
    _, b, raw = await queued_b(p)
    dispatcher, _ = compose(p)
    queue = await queue_for(p, raw)
    occupied = await p.s.h.resources.acquire(resource_type='agent', resource_id='approval-resource-occupied',
        worker_id='isolated-occupant', lease_seconds=120)
    before = facts(p), native_originals(p)
    try:
        assert await worker(p, queue, dispatcher).run_once() == 0
        assert before == (facts(p), native_originals(p))
        saved = await p.s.h.tasks.get(b.id)
        assert saved.status == 'queued' and saved.attempt_no == 0 and saved.attempt_id is None
        assert len(p.requests) == 1 and p.effects == []
    finally:
        await p.s.h.resources.retire(occupied)
    await asyncio.sleep(.35)
    assert await worker(p, queue, dispatcher, name='admitted-approval').run_once() == 1
    assert (await p.s.h.tasks.get(b.id)).attempt_no == 1
    assert len(p.requests) == len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('condition', ['expired', 'live', 'observer_disabled', 'missing_settlement_port', 'old_reader', 'stopped', 'missing_expiry_port'])
async def test_original_approval_redelivery_admits_only_scoped_settlement_without_execution(
    approval_assessment, monkeypatch, caplog, condition,
):
    t, p = approval_assessment, approval_assessment.p
    asset = await freeze(t)
    caps = replace(recovery_caps(t), controlled_case_approval_expiry_observation_available=condition != 'observer_disabled')
    if condition == 'old_reader':
        caps = replace(caps, controlled_case_checkpoint_max_version=11)
    if condition != 'live':
        with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
            expire_lease(p, cur, 'session')
            if condition == 'stopped':
                cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET interrupt_requested=TRUE WHERE id=%s", (t.a.id,))
    dispatcher, runtime = compose(p, caps=caps)
    dispatcher._controlled_case_settlements = None if condition == 'missing_settlement_port' else recovery_service(t)
    raw = wire(p, t.a.id)
    queue = await queue_for(p, raw)
    before, native = database_digest(p.s), native_originals(p)
    forbidden_calls = []
    def forbidden(*args, **kwargs):
        forbidden_calls.append(True)
        raise AssertionError('Original approval recovery cannot acquire resources, adopt owner, execute or finalize')
    monkeypatch.setattr(RuntimeExecutionOwner, '__init__', forbidden)
    monkeypatch.setattr(p.s.h.resources, 'acquire', forbidden)
    monkeypatch.setattr(runtime._executor, 'execute', forbidden)
    monkeypatch.setattr(p.s.h.sessions, '_finalize_runtime_result', forbidden)
    if condition == 'missing_expiry_port':
        runtime._executor = None
    assert await worker(p, queue, dispatcher, name='original-approval-redelivery').run_once() == int(condition == 'expired'), (
        forbidden_calls, [(r.message, getattr(r, 'error_type', None), getattr(r, 'defer_reason', None)) for r in caplog.records if r.message.startswith('agent_case_')])
    assert forbidden_calls == []
    assert native_originals(p) == native and len(p.requests) == 2 and len(p.effects) == 1
    if condition != 'expired':
        assert database_digest(p.s) == before
        assert len(await queue.pending()) == 1
        assert (await p.s.h.tasks.get(t.a.id)).status == 'running'
        return
    observed = await p.s.h.tasks.get(t.a.id)
    assert observed.status == 'recovery_required' and observed.attempt_no == 1 and observed.attempt_id == t.a.attempt_id
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT * FROM {p.s.h.tasks._tasks} WHERE operation='case_settle' AND parent_task_id=%s", (t.a.id,))
        successor, = cur.fetchall()
    assert successor['status'] == 'queued' and successor['attempt_no'] == 0 and successor['attempt_id'] is None
    assert successor['input_payload']['case_settlement_admission']['assessment_sha256'] == asset.asset_sha256
    assert not await queue.pending() and (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    after = database_digest(p.s)
    # A persisted loss/admission is read material. Receipt reuse must remain
    # independent of the old execution/expiry writer and executor composition.
    runtime._executor = None
    dispatcher.set_framework_capabilities(replace(caps, controlled_case_approval_expiry_observation_available=False,
        controlled_case_settlement_admission_available=False, controlled_case_settlement_available=False,
        controlled_case_approval_settlement_recovery_available=False))
    await queue.enqueue(raw)
    assert await worker(p, queue, dispatcher, name='original-approval-admission-replay').run_once() == 1
    assert database_digest(p.s) == after and native_originals(p) == native


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['missing_runtime', 'missing_repark', 'claim', 'delivery', 'result',
    'finalization', 'assessment', 'settlement', 'progress', 'checkpoint', 'repark_reader', 'capability_mismatch'])
async def test_incomplete_approval_dispatch_never_takes_resource_or_owner(pending_formal, monkeypatch, change):
    p = pending_formal
    _, b, raw = await queued_b(p)
    caps = dispatch_caps()
    if change in {'claim', 'delivery', 'result', 'finalization', 'assessment', 'settlement', 'progress'}:
        caps = replace(caps, **{'controlled_case_approval_' + change + '_available': False})
    elif change == 'checkpoint':
        caps = replace(caps, controlled_case_checkpoint_max_version=7)
    elif change == 'repark_reader':
        caps = replace(caps, controlled_case_approval_repark_max_version=1)
    dispatcher, runtime = compose(p, caps=caps)
    if change == 'missing_runtime':
        dispatcher._controlled_case_runtime = None
    elif change == 'missing_repark':
        runtime._approval_reparks = None
    elif change == 'capability_mismatch':
        runtime._executor._framework_capabilities = replace(caps, controlled_case_approval_generation_available=False)
    calls = []
    def forbidden(*args, **kwargs):
        calls.append(True)
        raise AssertionError('Unavailable dispatch composition acquired resource or graph owner')
    monkeypatch.setattr(p.s.h.resources, 'acquire', forbidden)
    queue = await queue_for(p, raw)
    before = facts(p), native_originals(p)
    assert await worker(p, queue, dispatcher).run_once() == 0
    assert calls == []
    assert before == (facts(p), native_originals(p))
    assert (await p.s.h.tasks.get(b.id)).attempt_no == 0 and len(p.requests) == 1 and p.effects == []


def configure_formal_completion(p, monkeypatch):
    from tests import test_framework_chat_models as provider

    expected = {step.item.key: deepcopy(step.item.instructions if step.item.kind == 'prepare' else step.content_json)
        for step in p.s.asset.context.steps}
    receipt = {'schema_version': 1, 'steps': [{'item_key': key, 'status': 'passed', 'summary': 'local evidence check',
        'checks': [], 'outputs': {}} for key in expected]}
    reply = provider._reply('openai_chat_completions')
    def response(transport):
        assert transport == 'openai_chat_completions'
        result = deepcopy(reply)
        result['choices'][0]['message']['content'] = json.dumps(receipt, ensure_ascii=False)
        return result
    async def handle(arguments, context):
        p.effects.append((arguments, context.call_id, context.tool_job_id))
        for step in receipt['steps']:
            step['checks'] = [{'name': 'original fixture evidence', 'expected_path_tokens': [], 'operator': 'equals',
                'observations': [{'call_id': context.call_id, 'output_path_tokens': ['expectations', step['item_key']]}]}]
        return {'status': 'completed', 'summary': 'local fixture only', 'expectations': deepcopy(expected),
            'artifacts': [{'type': 'text', 'label': 'fixture evidence', 'content': 'original local evidence'}]}
    monkeypatch.setattr(provider, '_reply', response)
    p.bridge.runtime._tool_runtime_service._handlers['inspect_source'] = handle


@pytest.mark.asyncio
@pytest.mark.parametrize('pending_formal', [{'single_tool': True}], indirect=True)
async def test_dispatcher_new_batch_then_final_settlement_is_once_and_writer_off_ack_is_read_only(pending_formal, monkeypatch):
    from tests.test_controlled_case_approval_generation import next_reply

    p = pending_formal
    root, a, raw = await queued_b(p, path='a.py')
    dispatcher, runtime = compose(p)
    queue = await queue_for(p, raw)
    with monkeypatch.context() as patch:
        next_reply(patch)
        assert await worker(p, queue, dispatcher).run_once() == 1
    parked = await reparks(p).acknowledge_delivery(raw, capabilities=dispatch_caps())
    assert parked.schema_version == 2 and len(p.requests) == 2 and len(p.effects) == 1
    c = await submissions(p).submit(wire(p, p.h.task.id), parked.batch[0].approval_id,
        ApprovalDecisionRequest(decision='approved'), capabilities=dispatch_caps())
    c_wire = wire(p, c.id)
    configure_formal_completion(p, monkeypatch)
    await queue.enqueue(c_wire)
    assert await worker(p, queue, dispatcher, name='formal-c-dispatch').run_once() == 1
    saved = await p.s.d.runs.get_run(p.s.item.run_id)
    result, = saved.results
    assert result.status == 'passed' and result.attempt_id == p.s.attempt.id
    assert (await p.s.h.tasks.get(c.id)).status == 'completed'
    receipt = await runtime.acknowledge_delivery(c_wire, capabilities=dispatch_caps())
    assert receipt.result_id == result.id and len(p.requests) == 3 and len(p.effects) == 2
    before = facts(p), native_originals(p)
    runtime._executor = None
    dispatcher.set_framework_capabilities(replace(dispatch_caps(), controlled_case_approval_claim_available=False,
        controlled_case_approval_result_available=False, controlled_case_approval_finalization_available=False,
        controlled_case_approval_assessment_available=False, controlled_case_approval_settlement_available=False,
        controlled_case_approval_generation_available=False, controlled_case_approval_repark_available=False))
    await queue.enqueue(c_wire)
    assert await worker(p, queue, dispatcher, name='formal-c-ack-only').run_once() == 1
    assert before == (facts(p), native_originals(p))


@pytest.mark.asyncio
async def test_approval_admission_renews_reserved_resource_before_claim_returns(pending_formal, monkeypatch):
    p = pending_formal
    _, b, raw = await queued_b(p)
    dispatcher, runtime = compose(p)
    p.h.settings.orchestration.resource_default_lease_seconds = 2
    queue = await queue_for(p, raw)
    entered, release = asyncio.Event(), asyncio.Event()
    claim, renew = runtime.claim_approval_delivery, p.s.h.resources.renew
    renewals = []
    async def delayed_claim(*args, **kwargs):
        entered.set()
        await release.wait()
        return await claim(*args, **kwargs)
    async def recorded_renew(*args, **kwargs):
        result = await renew(*args, **kwargs)
        renewals.append(result)
        return result
    monkeypatch.setattr(runtime, 'claim_approval_delivery', delayed_claim)
    monkeypatch.setattr(p.s.h.resources, 'renew', recorded_renew)
    before = facts(p), native_originals(p)
    operation = asyncio.create_task(worker(p, queue, dispatcher, name='slow-approval-admission').run_once())
    try:
        async with asyncio.timeout(10):
            await entered.wait()
        await asyncio.sleep(2.2)
        assert len(await p.s.h.resources.list_active()) == 1, 'Reserved approval resource expired before owner claim returned'
        assert len(renewals) >= 2 and all(renewals)
        assert before == (facts(p), native_originals(p))
        assert len(p.requests) == 1 and p.effects == []
    finally:
        release.set()
        processed = await operation
    assert processed == 1
    parked = await reparks(p).acknowledge_delivery(raw, capabilities=dispatch_caps())
    assert parked.task_id == b.id and (await p.s.h.tasks.get(b.id)).attempt_no == 1
    assert len(p.requests) == len(p.effects) == 1
    assert await p.s.h.resources.list_active() == []
    assert (await p.s.h.redis.xpending(queue.stream, queue.group))['pending'] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['resource', 'cancel'])
async def test_unknown_approval_claim_reply_keeps_original_claim_and_drains_waiter(pending_formal, monkeypatch, failure):
    from threading import Event
    from tests.test_controlled_case_projection_parts import checkpoint

    p = pending_formal
    _, b, raw = await queued_b(p)
    dispatcher, runtime = compose(p)
    p.h.settings.orchestration.resource_default_lease_seconds = 2
    queue = await queue_for(p, raw)
    continuation = runtime._executor._approval_continuations
    claim, renew = continuation._claim, p.s.h.resources.renew
    entered, release, finished = Event(), Event(), Event()
    executions = []
    def committed_before_reply(*args, **kwargs):
        result = claim(*args, **kwargs)
        entered.set()
        try:
            assert release.wait(30), 'Original approval claim reply gate timed out'
            return result
        finally:
            finished.set()
    async def resource_lost(*args, **kwargs):
        if failure == 'resource' and entered.is_set():
            return False
        return await renew(*args, **kwargs)
    async def forbidden(*args, **kwargs):
        executions.append(True)
        raise AssertionError('Unknown approval claim reply cannot begin a graph')
    monkeypatch.setattr(continuation, '_claim', committed_before_reply)
    monkeypatch.setattr(p.s.h.resources, 'renew', resource_lost)
    monkeypatch.setattr(runtime, 'execute', forbidden)
    before = native_originals(p), deepcopy(checkpoint(p).checkpoint_payload), await p.s.h.tasks.get(p.h.task.id)
    operation = asyncio.create_task(worker(p, queue, dispatcher, name='unknown-approval-claim').run_once())
    try:
        assert await asyncio.to_thread(entered.wait, 20)
        async with asyncio.timeout(10):
            if failure == 'cancel':
                operation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await operation
            else:
                assert await operation == 0
    finally:
        if not operation.done():
            operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)
        release.set()
        assert await asyncio.to_thread(finished.wait, 10)
    stored = await p.s.h.tasks.get(b.id)
    assert stored.status == 'claimed' and stored.attempt_no == 1 and stored.result_payload is None
    assert (native_originals(p), checkpoint(p).checkpoint_payload, await p.s.h.tasks.get(p.h.task.id)) == before
    assert executions == [] and len(p.requests) == 1 and p.effects == []
    assert await p.s.h.resources.list_active() == [] and await p.s.h.resources.usage_snapshot() == {}
    assert (await p.s.h.redis.xpending(queue.stream, queue.group))['pending'] == 1


@pytest.mark.asyncio
async def test_approval_dispatch_keeps_captured_capabilities_after_resource_await(pending_formal, monkeypatch):
    p = pending_formal
    _, b, raw = await queued_b(p)
    captured = dispatch_caps()
    replacement = replace(captured, controlled_case_approval_delivery_available=False)
    dispatcher, runtime = compose(p, caps=captured)
    queue = await queue_for(p, raw)
    acquire = p.s.h.resources.acquire
    service = runtime._executor._approval_continuations
    observed = []
    root = await p.s.h.tasks.get(p.h.task.id)

    async def acquire_then_replace(*args, **kwargs):
        lease = await acquire(*args, **kwargs)
        dispatcher.set_framework_capabilities(replacement)
        monkeypatch.setattr(runtime._executor, "_framework_capabilities", replacement)
        return lease

    def observe(name, original):
        async def call(*args, **kwargs):
            observed.append((name, kwargs["capabilities"]))
            return await original(*args, **kwargs)
        return call

    monkeypatch.setattr(p.s.h.resources, "acquire", acquire_then_replace)
    for name in ("claim", "prepare_runtime", "begin", "prepare_delivery", "apply_decision", "read_tool_projection"):
        monkeypatch.setattr(service, name, observe(name, getattr(service, name)))
    assert await worker(p, queue, dispatcher, name="captured-formal-dispatch").run_once() == 1
    assert [name for name, _ in observed] == ["claim", "prepare_runtime", "begin", "prepare_delivery", "apply_decision", "read_tool_projection"]
    assert all(value is captured for _, value in observed)
    assert dispatcher._framework_capabilities is replacement and runtime._executor._framework_capabilities is replacement
    parked = await reparks(p).acknowledge_delivery(raw, capabilities=captured)
    assert parked.task_id == b.id and len(parked.batch) == 1
    assert await p.s.h.tasks.get(p.h.task.id) == root
    assert len(p.requests) == len(p.effects) == 1 and await p.s.h.resources.list_active() == []
    assert (await p.s.h.redis.xpending(queue.stream, queue.group))["pending"] == 0
    a = await submissions(p).submit(wire(p, p.h.task.id), parked.batch[0].approval_id,
        ApprovalDecisionRequest(decision="approved"), capabilities=captured)
    await queue.enqueue(wire(p, a.id))
    before = facts(p), native_originals(p)
    assert await worker(p, queue, dispatcher, name="subsequent-formal-dispatch").run_once() == 0
    assert (facts(p), native_originals(p)) == before
    assert (await p.s.h.tasks.get(a.id)).attempt_no == 0
    assert len(p.requests) == len(p.effects) == 1


@pytest.mark.asyncio
async def test_approval_dispatch_uses_only_explicit_delivery_capabilities_when_executor_has_no_default(pending_formal):
    p = pending_formal
    _, b, raw = await queued_b(p)
    captured = dispatch_caps()
    dispatcher, runtime = compose(p, caps=captured)
    runtime._executor._framework_capabilities = None
    queue = await queue_for(p, raw)
    original_root = await p.s.h.tasks.get(p.h.task.id)
    assert await worker(p, queue, dispatcher, name="explicit-capability-composition").run_once() == 1
    parked = await reparks(p).acknowledge_delivery(raw, capabilities=captured)
    assert parked.task_id == b.id and len(parked.batch) == 1
    assert runtime._executor._framework_capabilities is None
    assert await p.s.h.tasks.get(p.h.task.id) == original_root
    assert (await p.s.h.tasks.get(b.id)).attempt_no == 1 and len(p.requests) == len(p.effects) == 1
    assert await p.s.h.resources.list_active() == []
    assert (await p.s.h.redis.xpending(queue.stream, queue.group))["pending"] == 0
