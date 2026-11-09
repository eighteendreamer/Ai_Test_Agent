"""New native batches retain their root and use the same parking/claim kernel."""
from copy import deepcopy
from dataclasses import replace
import json

import pytest

from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.schemas.framework_runtime_result import FrameworkRuntimeResult
from src.schemas.framework_approval import approval_value_hash
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.execution_context import framework_owner_scope
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
from src.runtime.store import ContinuationLeaseLostError
from src.runtime.task_deferred import TaskDeferred
from src.schemas.session import ApprovalDecisionRequest
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_runtime import owned, ports
from tests.test_controlled_case_approval_repark import implementation as reparks
from tests.test_controlled_case_approval_claim import implementation as continuations, wire
from tests.test_controlled_case_approval_submission import implementation as submissions
from tests.test_controlled_case_approval_progress import implementation as progress
from tests.test_controlled_case_approval_result import result_caps
from tests.test_controlled_case_approval_wait import implementation as waits, facts


def generation_caps():
    return replace(result_caps(), controlled_case_approval_repark_available=True,
        controlled_case_approval_generation_available=True)


def next_reply(monkeypatch, call_id="C", *, sibling=False):
    from tests import test_framework_chat_models as provider

    reply = provider._tool_reply("openai_chat_completions")
    call, = reply["choices"][0]["message"]["tool_calls"]
    call["id"], call["function"]["arguments"] = call_id, '{"path":"c.py"}'
    if sibling:
        other = deepcopy(call)
        other['id'], other['function']['arguments'] = 'D', '{"path":"d.py"}'
        reply['choices'][0]['message']['tool_calls'].append(other)
    monkeypatch.setattr(provider, "_reply", lambda transport: reply)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approved", "denied"])
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_a_to_c_parking_then_c_terminal_keeps_the_original_run_and_history(pending_formal, monkeypatch, decision):
    p = pending_formal
    root, a = await owned(p, decision, path="a.py")
    producer = await p.s.h.tasks.get(p.h.task.id)
    caps, service = generation_caps(), reparks(p)
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime, approval_wait_service=waits(p),
        approval_repark_service=service)
    _, worker = ports(p, caps=caps)
    with monkeypatch.context() as patch:
        next_reply(patch)
        result = await runtime.execute(a, executor=worker, resource_id="generation-c-park", fencing_token=2)
    parked = result.approval_repark_receipt
    assert parked.schema_version == 2 and parked.origin_task_id == producer.id
    assert parked.task_id == a.id and parked.parent_wait_sha256 == a.input["controlled_case_approval_admission"]["wait_sha256"]
    assert result.approval_wait_receipt is result.settlement_receipt is result.result_asset is None
    asset = await progress(p).read(wire(p, a.id), capabilities=caps)
    assert asset.schema_version == 2 and asset.state == result.state
    assert asset.parent_state_sha256 == root.asset_sha256
    assert asset.state["tool_results"][0] == result.approval_tool_projection.record.model_dump(mode="json")
    assert asset.state["tool_results"][1]["input"] == {"path": "c.py"}
    assert asset.state["tool_results"][1]["status"] == "waiting_approval"
    assert asset.state["event_log"][:len(root.state["event_log"])] == root.state["event_log"]
    assert asset.root_model_budget != root.root_model_budget
    assert parked.model_ledger_sha256 == asset.model_ledger_sha256
    assert await waits(p).read_state(wire(p, producer.id), capabilities=caps) == root
    before = facts(p), native_originals(p)
    assert await service.acknowledge_delivery(wire(p, a.id), capabilities=caps) == parked
    assert before == (facts(p), native_originals(p))
    selected = parked.batch[0].approval_id
    submitted = await submissions(p).submit(wire(p, producer.id), selected,
        ApprovalDecisionRequest(decision="approved"), capabilities=caps)
    assert submitted.parent_task_id == producer.id
    c = await continuations(p).claim(wire(p, submitted.id), worker_id="generation-c-worker", capabilities=caps)
    prepared, current = await continuations(p).prepare_runtime(c, capabilities=caps)
    assert prepared == p.s.asset and current == asset
    final = await runtime.execute(c, executor=worker, resource_id="generation-c-terminal", fencing_token=3)
    assert final.graph_outcome.native_terminal is not None and not final.graph_outcome.native_interrupts
    assert final.result_asset is not None and final.result_asset.task_id == c.id
    final_state = FrameworkRuntimeResult.from_result(final.runtime_result).model_dump(mode="json")["state"]
    assert final_state["tool_results"][0] == asset.state["tool_results"][0]
    assert final_state["tool_messages"][0] == asset.state["tool_messages"][0]
    detail = await p.s.d.runs.get_run(p.s.item.run_id)
    attempt, = [item for item in detail.attempts if item.id == p.s.attempt.id]
    assert attempt.checkpoint_payload["approval_history"]["initial_wait"]["state_asset"] == root.model_dump(mode="json")
    assert len(attempt.checkpoint_payload["approval_history"]["progress_assets"]) == 1
    assert await p.s.h.tasks.get(producer.id) == producer and detail.results == []
    assert len(p.requests) == 3 and len(p.effects) == 1 + (decision == "approved")
    before = facts(p), native_originals(p)
    with pytest.raises(TaskDeferred, match='checkpoint_format_unavailable'):
        await waits(p).read_state(wire(p, producer.id), capabilities=replace(caps, controlled_case_checkpoint_max_version=13))
    assert before == (facts(p), native_originals(p))


async def first_generation(p, monkeypatch, *, sibling=False):
    root, a = await owned(p, path="a.py")
    caps, service = generation_caps(), reparks(p)
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime, approval_repark_service=service)
    _, worker = ports(p, caps=caps)
    with monkeypatch.context() as patch:
        next_reply(patch, sibling=sibling)
        result = await runtime.execute(a, executor=worker, resource_id="generation-first", fencing_token=2)
    return root, a, result, runtime, worker, service


async def claim_selected(p, parked, *, path=None):
    asset = await progress(p).read(wire(p, parked.task_id), capabilities=generation_caps())
    selected = next(record['approval_id'] for record in asset.state['tool_results']
        if record['status'] == 'waiting_approval' and (path is None or record['input']['path'] == path))
    submitted = await submissions(p).submit(wire(p, p.h.task.id), selected,
        ApprovalDecisionRequest(decision="approved"), capabilities=generation_caps())
    return await continuations(p).claim(wire(p, submitted.id), worker_id="generation-next-worker", capabilities=generation_caps())


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_two_new_generations_keep_all_previous_parking_receipts_readable(pending_formal, monkeypatch):
    p = pending_formal
    root, a, first, runtime, worker, service = await first_generation(p, monkeypatch)
    c = await claim_selected(p, first.approval_repark_receipt)
    with monkeypatch.context() as patch:
        next_reply(patch, "E")
        second = await runtime.execute(c, executor=worker, resource_id="generation-second", fencing_token=3)
    asset = await progress(p).read(wire(p, c.id), capabilities=generation_caps())
    parent = await progress(p).read(wire(p, a.id), capabilities=generation_caps())
    assert asset.parent_state_sha256 == parent.asset_sha256
    assert asset.state['tool_results'][:1] == parent.state['tool_results'][:1]
    assert [n.tool_call_id for n in asset.natives] == ['E']
    before = facts(p), native_originals(p)
    assert await service.acknowledge_delivery(wire(p, a.id), capabilities=generation_caps()) == first.approval_repark_receipt
    assert await service.acknowledge_delivery(wire(p, c.id), capabilities=generation_caps()) == second.approval_repark_receipt
    assert before == (facts(p), native_originals(p))
    e = await claim_selected(p, second.approval_repark_receipt)
    final = await runtime.execute(e, executor=worker, resource_id="generation-last", fencing_token=4)
    assert final.result_asset is not None
    assert len(p.requests) == 4 and len(p.effects) == 3
    assert await waits(p).read_state(wire(p, p.h.task.id), capabilities=generation_caps()) == root


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_new_generation_siblings_keep_ordinals_when_d_returns_before_c(pending_formal, monkeypatch):
    p = pending_formal
    _, a, first, runtime, worker, service = await first_generation(p, monkeypatch, sibling=True)
    d = await claim_selected(p, first.approval_repark_receipt, path='d.py')
    current = await progress(p).read(wire(p, a.id), capabilities=generation_caps())
    c_id = next(r['approval_id'] for r in current.state['tool_results'] if r['input']['path'] == 'c.py')
    queued = await submissions(p).submit(wire(p, p.h.task.id), c_id,
        ApprovalDecisionRequest(decision='approved'), capabilities=generation_caps())
    before = facts(p), native_originals(p)
    with pytest.raises(TaskDeferred, match='already owned'):
        await continuations(p).claim(wire(p, queued.id), worker_id='no-parallel-generation', capabilities=generation_caps())
    assert before == (facts(p), native_originals(p))
    result = await runtime.execute(d, executor=worker, resource_id="generation-d-first", fencing_token=3)
    assert len(p.requests) == 2 and len(p.effects) == 2
    saved = await progress(p).read(wire(p, d.id), capabilities=generation_caps())
    assert saved.schema_version == 1 and result.approval_repark_receipt.schema_version == 2
    assert [r['input']['path'] for r in saved.state['tool_results']] == ['a.py', 'c.py', 'd.py']
    assert [r['status'] for r in saved.state['tool_results']] == ['completed', 'waiting_approval', 'completed']
    assert result.approval_tool_projection.message.metadata['ordinal'] == 3
    c = await claim_selected(p, result.approval_repark_receipt, path='c.py')
    final = await runtime.execute(c, executor=worker, resource_id="generation-c-last", fencing_token=4)
    assert final.result_asset is not None and len(p.requests) == 3 and len(p.effects) == 3
    assert await service.acknowledge_delivery(wire(p, a.id), capabilities=generation_caps()) == first.approval_repark_receipt


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ['retained_reply', 'parking_rollback', 'parking_reply'])
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_generation_faults_reuse_original_material_not_native_execution(pending_formal, monkeypatch, failure):
    p = pending_formal
    _, a = await owned(p, path='a.py')
    caps, service = generation_caps(), reparks(p)
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime, approval_repark_service=service)
    _, worker = ports(p, caps=caps)
    retain, park, append = service._progress.retain, service._repark, p.h.store.append_event_in_transaction

    async def lost_retain(*args, **kwargs):
        await retain(*args, **kwargs)
        raise RuntimeError('isolated generation retained reply loss')

    def lost_park(*args, **kwargs):
        park(*args, **kwargs)
        raise RuntimeError('isolated generation parking reply loss')

    def rollback(*args, **kwargs):
        observed = append(*args, **kwargs)
        if args[2].type == 'test_run.case_approval_reparked':
            raise RuntimeError('isolated generation parking rollback')
        return observed

    with monkeypatch.context() as patch:
        next_reply(patch)
        if failure == 'retained_reply':
            patch.setattr(service._progress, 'retain', lost_retain)
        elif failure == 'parking_reply':
            patch.setattr(service, '_repark', lost_park)
        else:
            patch.setattr(p.h.store, 'append_event_in_transaction', rollback)
        with pytest.raises(RuntimeError, match='isolated generation'):
            await runtime.execute(a, executor=worker, resource_id='generation-fault', fencing_token=2)
    asset = await progress(p).read(wire(p, a.id), capabilities=caps)
    assert asset.schema_version == 2 and len(p.requests) == 2 and len(p.effects) == 1
    frozen = facts(p), native_originals(p)
    with pytest.raises((FrameworkApprovalRecoveryRequired, ContinuationLeaseLostError)):
        await runtime.execute(a, executor=worker, resource_id='no-generation-replay', fencing_token=3)
    assert frozen == (facts(p), native_originals(p))
    if failure == 'parking_reply':
        before = facts(p), native_originals(p)
        parked = await service.acknowledge_delivery(wire(p, a.id), capabilities=replace(caps,
            controlled_case_approval_generation_available=False, controlled_case_approval_repark_available=False))
        assert before == (facts(p), native_originals(p))
    else:
        assert (await p.s.h.tasks.get(a.id)).status == 'running'
        with framework_owner_scope(a.runtime_owner):
            parked = await service.repark(a, capabilities=caps)
    assert parked.state_asset_sha256 == asset.asset_sha256
    c = await claim_selected(p, parked)
    final = await runtime.execute(c, executor=worker, resource_id='generation-recovered-c', fencing_token=4)
    assert final.result_asset is not None and len(p.requests) == 3 and len(p.effects) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('change,reason', [
    ({'controlled_case_checkpoint_max_version': 13}, 'checkpoint_format_unavailable'),
    ({'controlled_case_approval_repark_max_version': 1}, 'repark_format_unavailable'),
    ({'controlled_case_approval_progress_available': False}, 'progress_writer_unavailable'),
])
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_generation_formats_and_ports_are_required_before_begin(pending_formal, monkeypatch, change, reason):
    p = pending_formal
    _, a = await owned(p, path='a.py')
    caps, service = replace(generation_caps(), **change), reparks(p)
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime, approval_repark_service=service)
    _, worker = ports(p, caps=caps)
    before = facts(p), native_originals(p)
    with pytest.raises(TaskDeferred, match=reason):
        await runtime.execute(a, executor=worker, resource_id='no-generation-begin', fencing_token=2)
    assert before == (facts(p), native_originals(p))
    assert len(p.requests) == 1 and p.effects == [] and (await p.s.h.tasks.get(a.id)).status == 'claimed'


def test_generation_reader_inventory_does_not_enable_writers():
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.schemas.controlled_case_admission import controlled_case_material_schemas

    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    assert caps.controlled_case_checkpoint_max_version == 14 and caps.controlled_case_approval_repark_max_version == 2
    assert not caps.controlled_case_approval_generation_available
    assert not caps.controlled_case_approval_progress_available and not caps.controlled_case_approval_repark_available
    inventory = controlled_case_material_schemas()
    history = inventory['approval_history']['$defs']['ControlledCaseApprovalGenerationCheckpoint']
    assert history['properties']['schema_version']['const'] == 14
    assert inventory['approval_repark']['$defs']['ControlledCaseApprovalGenerationReparkReceipt'][
        'properties']['schema_version']['const'] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('reader,reason', [
    ({'controlled_case_checkpoint_max_version': 13}, 'checkpoint_format_unavailable'),
    ({'controlled_case_approval_repark_max_version': 1}, 'repark_format_unavailable'),
])
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_old_readers_reject_new_parking_without_admitting_a_decision(pending_formal, monkeypatch, reader, reason):
    p = pending_formal
    _, a, result, _, _, service = await first_generation(p, monkeypatch)
    caps = replace(generation_caps(), **reader)
    before = facts(p), native_originals(p)
    with pytest.raises(TaskDeferred, match=reason):
        await service.acknowledge_delivery(wire(p, a.id), capabilities=caps)
    with pytest.raises(TaskDeferred, match=reason):
        await submissions(p).submit(wire(p, p.h.task.id), result.approval_repark_receipt.batch[0].approval_id,
            ApprovalDecisionRequest(decision='approved'), capabilities=caps)
    assert before == (facts(p), native_originals(p))


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['slot', 'native_messages', 'event_reference', 'ledger'])
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_rehashed_generation_still_requires_original_projection_and_sources(pending_formal, monkeypatch, change):
    p = pending_formal
    _, a, _, _, _, _ = await first_generation(p, monkeypatch)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f'SELECT record FROM {p.s.d.runs._attempt_table} WHERE id=%s', (p.s.attempt.id,))
        record = cur.fetchone()['record']
        asset = record['checkpoint_payload']['progress_assets'][0]
        if change == 'slot':
            asset['state']['tool_messages'][0]['content'] = 'foreign display'
        elif change == 'native_messages':
            asset['native_messages'][0]['data']['content'] = 'foreign native input'
        elif change == 'event_reference':
            asset['event_references'][0]['event_sequence'] += 1
        else:
            from src.schemas.framework_model_call import FrameworkModelBudgetSnapshot

            asset['root_model_budget']['snapshot']['calls'][-1]['usage']['total_tokens'] += 1
            budget = asset['root_model_budget']
            budget['sha256'] = approval_value_hash({k: v for k, v in budget.items() if k != 'sha256'})
            asset['model_ledger_sha256'] = approval_value_hash(FrameworkModelBudgetSnapshot.model_validate(
                budget['snapshot']).model_dump(mode='json'))
        asset['asset_sha256'] = approval_value_hash({k: v for k, v in asset.items() if k != 'asset_sha256'})
        cur.execute(f'UPDATE {p.s.d.runs._attempt_table} SET record=%s::jsonb WHERE id=%s',
            (json.dumps(record), p.s.attempt.id))
        cur.execute(f"UPDATE {p.h.settings.database.postgres_event_table} SET payload=jsonb_set(payload,"
            "'{state_asset_sha256}',to_jsonb(%s::text)) WHERE type='test_run.case_approval_progress_retained' "
            "AND payload->>'task_id'=%s", (asset['asset_sha256'], a.id))
    before = facts(p), native_originals(p)
    with pytest.raises((ValueError, FrameworkApprovalRecoveryRequired)):
        await progress(p).read(wire(p, a.id), capabilities=generation_caps())
    assert before == (facts(p), native_originals(p)) and len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_retained_generation_cannot_replace_missing_atomic_parking_original(pending_formal, monkeypatch):
    p = pending_formal
    _, a, result, _, _, _ = await first_generation(p, monkeypatch)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f'UPDATE {p.s.h.tasks._tasks} SET result_payload=NULL WHERE id=%s', (a.id,))
    before = facts(p), native_originals(p)
    with pytest.raises(FrameworkApprovalRecoveryRequired, match='original completed successor/receipt'):
        await submissions(p).submit(wire(p, p.h.task.id), result.approval_repark_receipt.batch[0].approval_id,
            ApprovalDecisionRequest(decision='approved'), capabilities=generation_caps())
    assert before == (facts(p), native_originals(p))


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', ['port', 'repark_writer'])
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_explicit_generation_writer_cannot_begin_without_parking_composition(pending_formal, missing):
    p = pending_formal
    _, a = await owned(p, path='a.py')
    caps = replace(generation_caps(), controlled_case_approval_repark_available=missing != 'repark_writer')
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime,
        approval_repark_service=None if missing == 'port' else reparks(p))
    _, worker = ports(p, caps=caps)
    before = facts(p), native_originals(p)
    with pytest.raises(TaskDeferred, match='generation_port_unavailable' if missing == 'port' else 'repark_writer_unavailable'):
        await runtime.execute(a, executor=worker, resource_id='no-unparkable-generation', fencing_token=2)
    assert before == (facts(p), native_originals(p))


@pytest.mark.asyncio
@pytest.mark.parametrize('lease', ['session', 'owner', 'formal'])
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_generation_final_parking_deadline_rolls_back_but_keeps_retained_material(pending_formal, monkeypatch, lease):
    from tests.test_controlled_case_approval_runtime import expire_lease

    p = pending_formal
    _, a = await owned(p, path='a.py')
    caps, service = generation_caps(), reparks(p)
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime, approval_repark_service=service)
    _, worker = ports(p, caps=caps)
    def retained_only(*args, **kwargs):
        raise RuntimeError('isolated generation stop before parking')
    with monkeypatch.context() as patch:
        next_reply(patch)
        patch.setattr(service, '_repark', retained_only)
        with pytest.raises(RuntimeError, match='stop before parking'):
            await runtime.execute(a, executor=worker, resource_id='retain-for-deadline', fencing_token=2)
    asset = await progress(p).read(wire(p, a.id), capabilities=caps)
    settled, append = service._waits._require_settled_tool_activity, p.h.store.append_event_in_transaction
    reached = []
    def shorten(cur, *args):
        value = settled(cur, *args)
        expire_lease(p, cur, lease, delay='1 second')
        return value
    def cross(cur, session_id, event, **kwargs):
        value = append(cur, session_id, event, **kwargs)
        if event.type == 'test_run.case_approval_reparked':
            reached.append(True)
            cur.execute('SELECT pg_sleep(1.1)')
        return value
    before = facts(p), native_originals(p)
    with monkeypatch.context() as patch, framework_owner_scope(a.runtime_owner):
        patch.setattr(service._waits, '_require_settled_tool_activity', shorten)
        patch.setattr(p.h.store, 'append_event_in_transaction', cross)
        with pytest.raises(ContinuationLeaseLostError):
            await service.repark(a, capabilities=caps)
    assert reached == [True] and before == (facts(p), native_originals(p))
    assert await progress(p).read(wire(p, a.id), capabilities=caps) == asset
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_new_generation_reaches_the_sole_finalizer_assessment_settlement_and_read_only_ack(pending_formal, monkeypatch):
    from src.runtime.controlled_case_assessment import ControlledCaseAssessments
    from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
    from src.runtime.controlled_case_settlement import ControlledCaseSettlements

    p = pending_formal
    root, a, first, _, _, service = await first_generation(p, monkeypatch)
    c = await claim_selected(p, first.approval_repark_receipt)
    from tests import test_framework_chat_models as provider

    expected = {step.item.key: deepcopy(step.item.instructions if step.item.kind == 'prepare' else step.content_json)
        for step in p.s.asset.context.steps}
    formal = {'schema_version': 1, 'steps': [{'item_key': key, 'status': 'passed', 'summary': 'local fixture check',
        'checks': [], 'outputs': {}} for key in expected]}
    reply = provider._reply('openai_chat_completions')
    def response(transport):
        assert transport == 'openai_chat_completions'
        result = deepcopy(reply)
        result['choices'][0]['message']['content'] = json.dumps(formal, ensure_ascii=False)
        return result
    async def handle(arguments, context):
        p.effects.append((arguments, context.call_id, context.tool_job_id))
        for step in formal['steps']:
            step['checks'] = [{'name': 'original fixture evidence', 'expected_path_tokens': [], 'operator': 'equals',
                'observations': [{'call_id': context.call_id, 'output_path_tokens': ['expectations', step['item_key']]}]}]
        return {'status': 'completed', 'summary': 'fixture only, not a real target', 'expectations': deepcopy(expected),
            'artifacts': [{'type': 'text', 'label': 'local evidence', 'content': 'original fixture evidence'}]}
    monkeypatch.setattr(provider, '_reply', response)
    p.bridge.runtime._tool_runtime_service._handlers['inspect_source'] = handle
    caps = replace(generation_caps(), controlled_case_approval_finalization_available=True,
        controlled_case_approval_assessment_available=True, controlled_case_approval_settlement_available=True)
    settlements = ControlledCaseSettlements(p.s.h.tasks)
    runtime = ControlledCaseRuntime(runtime_service=p.bridge.runtime, session_service=p.s.h.sessions,
        assessment_service=ControlledCaseAssessments(p.s.h.tasks), settlement_service=settlements,
        approval_repark_service=service)
    _, worker = ports(p, caps=caps)
    final = await runtime.execute(c, executor=worker, resource_id='generation-formal-settlement', fencing_token=3)
    receipt = final.settlement_receipt
    assert receipt is not None and final.conversation_response is not None and final.assessment_asset is not None
    detail = await p.s.d.runs.get_run(p.s.item.run_id)
    result, = detail.results
    item = next(i for i in detail.items if i.id == p.s.item.id)
    attempt = next(t for t in detail.attempts if t.id == p.s.attempt.id)
    assert result.id == item.result_id == receipt.result_id
    assert result.attempt_id == p.s.attempt.id and item.status == attempt.status == result.status
    assert result.status == final.assessment_asset.completion.status == 'passed'
    assert attempt.checkpoint_version == 13
    assert attempt.checkpoint_payload['approval_history']['schema_version'] == 14
    assert attempt.checkpoint_payload['approval_history']['initial_wait']['state_asset'] == root.model_dump(mode='json')
    before = facts(p), native_originals(p)
    reader = ControlledCaseResultReader(p.s.h.tasks, approval_continuations=continuations(p), capabilities=caps)
    assert await settlements.acknowledge_delivery(wire(p, c.id), capabilities=caps, controlled_case_reader=reader) == receipt
    assert await service.acknowledge_delivery(wire(p, a.id), capabilities=caps) == first.approval_repark_receipt
    assert before == (facts(p), native_originals(p))
    assert len(p.requests) == 3 and len(p.effects) == 2
