"""Late formal stop intent must cover the gap before settlement admission."""
from copy import deepcopy
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_task_control import SETTLEMENT_SCOPE
from src.runtime.task_deferred import TaskDeferred
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_assessment import approval_assessment_ready, approval_assessment
from tests.test_controlled_case_approval_recovery import lost_approval, caps, service, protected
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_projection_parts import checkpoint
from tests.test_controlled_case_assessment import assessment_case
from tests.test_controlled_case_settlement_recovery import recovery_case, ensure
from tests.test_controlled_case_recovery_settlement import origin_identity
from tests.test_controlled_case_settlement_ack import originals_digest
from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload


@pytest.mark.asyncio
async def test_late_stop_also_blocks_an_initial_case_execute_producer(recovery_case):
    p = recovery_case
    assert p.h.task.operation == 'case_execute'
    original, native, saved_checkpoint = origin_identity(p), native_originals(p), deepcopy(checkpoint(p))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.s.h.app), base_url='http://test') as client:
        response = await client.post('/sessions/' + p.s.session.id + '/interrupt', json={
            'reason': 'Stop the initial lost formal producer.', 'source': 'user'})
        assert response.status_code == 200, response.text
        assert response.json()['control_state'] == 'interrupted' and not response.json()['is_resumable']
        after = originals_digest(p)
        repeated = await client.post('/sessions/' + p.s.session.id + '/interrupt', json={
            'reason': 'Repeat the initial producer stop.', 'source': 'user'})
        assert repeated.status_code == 200 and repeated.json() == response.json()
    with pytest.raises((RuntimeError, TaskDeferred)):
        await ensure(p)
    assert originals_digest(p) == after and origin_identity(p) == original
    assert native_originals(p) == native and checkpoint(p) == saved_checkpoint
    with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT id FROM {p.s.h.tasks._tasks} WHERE operation='case_settle' AND parent_task_id=%s", (p.h.task.id,))
        assert cur.fetchall() == []
    assert (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('window', ['before_admission', 'after_admission'])
async def test_http_stop_after_expiry_preserves_producer_and_blocks_future_settlement(lost_approval, window):
    t, p = lost_approval, lost_approval.p
    port, raw = service(t), wire(p, t.a.id)
    successor = await port.ensure(raw, capabilities=caps(t)) if window == 'after_admission' else None
    original, native, saved_checkpoint = protected(t), native_originals(p), deepcopy(checkpoint(p))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.s.h.app), base_url='http://test') as client:
        response = await client.post('/sessions/' + p.s.session.id + '/interrupt', json={
            'reason': 'Stop the uncompleted formal settlement.', 'source': 'user'})
        assert response.status_code == 200, response.text
        control = response.json()
        assert control['control_state'] == 'interrupted' and not control['is_resumable']
        session = await p.s.h.store.get_session(p.s.session.id)
        assert session.metadata['control']['last_interrupt_scope'] == SETTLEMENT_SCOPE
        assert session.metadata['control']['last_interrupt_binding_id'] == t.a.runtime_binding.binding_id
        assert 'turn_lease_token' not in session.metadata
        assert protected(t) == original and native_originals(p) == native and checkpoint(p) == saved_checkpoint
        after = database_digest(p.s)
        repeated = await client.post('/sessions/' + p.s.session.id + '/interrupt', json={
            'reason': 'Repeated stop must not write again.', 'source': 'user'})
        assert repeated.status_code == 200, repeated.text
        assert database_digest(p.s) == after
    if successor is None:
        with pytest.raises((RuntimeError, TaskDeferred)):
            await port.ensure(raw, capabilities=caps(t))
    else:
        repeated = await port.ensure(raw, capabilities=caps(t))
        assert repeated.id == successor.id and repeated.status == 'cancelled' and repeated.attempt_no == 0
        with pytest.raises((RuntimeError, TaskDeferred)):
            await port.claim(wire(p, successor.id), worker_id='cannot-restart-stopped-settlement', capabilities=caps(t))
    assert database_digest(p.s) == after
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT id FROM {p.s.h.tasks._tasks} WHERE operation='case_settle' AND parent_task_id=%s", (t.a.id,))
        assert len(cur.fetchall()) == int(successor is not None)
    assert (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    assert protected(t) == original and native_originals(p) == native and checkpoint(p) == saved_checkpoint
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
async def test_completed_formal_result_is_not_an_unsettled_stop_candidate(lost_approval):
    t, p = lost_approval, lost_approval.p
    port, raw = service(t), wire(p, t.a.id)
    task = await port.ensure(raw, capabilities=caps(t))
    lease = await port.claim(wire(p, task.id), worker_id='settle-before-stop', capabilities=caps(t))
    receipt = await port.complete(lease, capabilities=caps(t))
    original, before = protected(t), database_digest(p.s)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.s.h.app), base_url='http://test') as client:
        response = await client.post('/sessions/' + p.s.session.id + '/interrupt', json={
            'reason': 'The completed result must remain unchanged.', 'source': 'user'})
    assert response.status_code == 400, response.text
    assert database_digest(p.s) == before and protected(t) == original
    assert await port.acknowledge(wire(p, task.id), capabilities=caps(t)) == receipt
    assert len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == 1
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('started', [False, True])
async def test_old_scoped_stop_survives_a_later_turn_and_its_own_interrupt(lost_approval, started):
    t, p = lost_approval, lost_approval.p
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.s.h.app), base_url='http://test') as client:
        stopped = await client.post('/sessions/' + p.s.session.id + '/interrupt', json={
            'reason': 'Stop the lost formal producer before admission.', 'source': 'user'})
        assert stopped.status_code == 200, stopped.text
        original, native = protected(t), native_originals(p)
        new = SimpleNamespace(session_id=p.s.session.id)
        binding = make_binding(new.session_id, 'later-' + uuid4().hex)
        command = make_command(new, binding).model_copy(update={'project_id': p.s.session.project_id})
        future = await p.s.h.tasks.submit_v2(command,
            make_payload().model_copy(update={'submit_mode': 'queued'}), make_message(new, binding), idempotency_key=uuid4().hex)
        if started:
            acquired = await p.s.h.tasks.claim(future.id, worker_id='legitimate-later-turn', expected_binding=binding)
            assert acquired.status == 'claimed' and acquired.attempt_no == 1
        second = await client.post('/sessions/' + p.s.session.id + '/interrupt', json={
            'reason': 'This second stop targets only the later Turn.', 'source': 'user'})
        assert second.status_code == 200, second.text
        after_second = database_digest(p.s)
        repeated = await client.post('/sessions/' + p.s.session.id + '/interrupt', json={
            'reason': 'Repeat the stop of the later Turn.', 'source': 'user'})
        assert repeated.status_code == 200, repeated.text
        assert database_digest(p.s) == after_second
    assert (await p.s.h.tasks.get(future.id)).status == ('interrupted' if started else 'cancelled')
    assert protected(t) == original and native_originals(p) == native
    before = database_digest(p.s)
    with pytest.raises((RuntimeError, TaskDeferred)):
        await service(t).ensure(wire(p, t.a.id), capabilities=caps(t))
    assert database_digest(p.s) == before and (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
async def test_late_stop_intent_and_its_audit_commit_or_roll_back_together(lost_approval, monkeypatch):
    t, p = lost_approval, lost_approval.p
    before = database_digest(p.s)
    append = p.s.h.store.append_event_in_transaction
    def fail_audit(*args, **kwargs):
        inserted = append(*args, **kwargs)
        if args[2].type == 'runtime.interrupt_requested' and args[2].payload.get('scope') == SETTLEMENT_SCOPE:
            raise RuntimeError('isolated scoped stop audit rollback')
        return inserted
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.s.h.app), base_url='http://test') as client:
        with monkeypatch.context() as patch:
            patch.setattr(p.s.h.store, 'append_event_in_transaction', fail_audit)
            with pytest.raises(RuntimeError, match='scoped stop audit rollback'):
                await client.post('/sessions/' + p.s.session.id + '/interrupt', json={'reason': 'Stop atomically.', 'source': 'user'})
        assert database_digest(p.s) == before
        response = await client.post('/sessions/' + p.s.session.id + '/interrupt', json={'reason': 'Stop atomically.', 'source': 'user'})
        assert response.status_code == 200, response.text
    after = database_digest(p.s)
    with pytest.raises((RuntimeError, TaskDeferred)):
        await service(t).ensure(wire(p, t.a.id), capabilities=caps(t))
    assert database_digest(p.s) == after and len(p.requests) == 2 and len(p.effects) == 1
