"""Hard-kill the actual original approval producer, not a settlement surrogate."""
import asyncio
import json
import multiprocessing
from dataclasses import replace
from copy import deepcopy

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
from src.runtime.store import ContinuationLeaseLostError
from src.runtime.task_deferred import TaskDeferred
from src.schemas.session import ApprovalDecisionRequest
from src.schemas.framework_approval import approval_value_hash
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_dispatch import queued_b, dispatch_caps
from tests.test_controlled_case_approval_claim import wire, implementation as continuations
from tests.test_controlled_case_approval_submission import implementation as submissions
from tests.test_controlled_case_approval_progress import implementation as progress
from tests.test_controlled_case_approval_repark import implementation as reparks
from tests.test_controlled_case_approval_wait import facts
from tests.test_controlled_case_approval_runtime import expire_lease
from tests.test_controlled_case_settlement_dispatch import queue_for
from tests.framework_worker_diagnostics import controlled_case_approval_worker_process


def active_originals(p):
    """Complete affected rows except the explicitly renewed lease clocks.

    The real Dispatcher monitor must remain running during B's tool gate.
    Only its documented Session expiry, owner expiry and item expiry/update
    clock can advance; task/attempt/native/decision/material bytes cannot.
    """
    settings, tasks, runs = p.h.settings, p.s.h.tasks, p.s.d.runs
    tables = (*p.s.d.tables, tasks._tasks, tasks._attempts, settings.database.postgres_task_outbox_table,
        settings.database.postgres_message_table, settings.database.postgres_event_table,
        settings.database.postgres_session_table, tasks._tasks + '_runtime', tasks._tasks + '_message_stage',
        p.s.calls.budgets_table, p.s.calls.calls_table, settings.database.postgres_approval_table,
        settings.database.postgres_tool_job_table, settings.database.postgres_tool_artifact_table,
        tasks._tasks + '_interrupt', tasks._tasks + '_decision')
    values = {}
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        for table in tables:
            cur.execute(f'SELECT to_jsonb(t) AS row FROM {table} t ORDER BY to_jsonb(t)::text')
            rows = [r['row'] for r in cur.fetchall()]
            for row in rows:
                if table == settings.database.postgres_session_table:
                    row['metadata'].pop('turn_lease_expires_at', None)
                elif table == tasks._tasks + '_runtime':
                    row.pop('expires_at', None)
                elif table == runs._item_table:
                    row.pop('lease_expires_at', None)
                    row.pop('updated_at', None)
                    row['record'].pop('lease_expires_at', None)
                    row['record'].pop('updated_at', None)
            values[table] = rows
    return approval_value_hash(values), native_originals(p)


@pytest.mark.asyncio
@pytest.mark.parametrize('pending_formal', [{}, {'single_tool': True}], indirect=True)
@pytest.mark.parametrize('window', ['after_claim', 'before_progress', 'progress_transaction', 'progress_reply',
    'repark_transaction', 'repark_reply', 'before_redis_ack'])
async def test_original_b_producer_kill_retains_decision_pel_and_only_acks_actual_parking(pending_formal, monkeypatch, window):
    from redis.asyncio import Redis

    p = pending_formal
    generation = len(p.outcome.graph_outcome.native_interrupts) == 1
    root, b, raw = await queued_b(p, path='a.py' if generation else 'b.py')
    queue = await queue_for(p, raw)
    settings = p.h.settings.model_copy(deep=True)
    settings.orchestration.resource_default_lease_seconds = 2
    p.s.h.resources._cleanup_stream = p.s.h.prefix + ':cleanup'
    waiting = Redis.from_url(settings.database.redis_url, decode_responses=True, socket_timeout=65)
    gate = p.s.h.prefix + ':approval-producer-kill'
    context, children = multiprocessing.get_context('spawn'), []
    def start(mode, config=None, delivery=None):
        child = context.Process(target=controlled_case_approval_worker_process,
            args=(settings.model_dump(mode='json'), config, p.s.h.prefix, raw if delivery is None else delivery,
                gate + ':' + mode, mode))
        children.append(child)
        child.start()
        return child
    async def response(child, mode):
        value = None
        # Full frozen-result/finalizer/Assessment/settlement + its historical
        # ACK is longer than a parking-only read (observed >50s). Keep the
        # same actual child under a bounded wait, never restart after timeout.
        async with asyncio.timeout(150 if mode == 'finish' else 60):
            while value is None:
                value = await waiting.blpop(gate + ':' + mode, timeout=10)
                assert value is not None or child.is_alive(), f'Approval {mode} exited={child.exitcode}'
        await asyncio.to_thread(child.join, 10)
        assert not child.is_alive() and child.exitcode == 0
        return json.loads(value[1])
    try:
        original_root = await p.s.h.tasks.get(p.h.task.id)
        if generation:
            from tests.test_controlled_case_approval_generation import next_reply

            next_reply(monkeypatch)
        producer = start(window, p.config.model_dump(mode='json'))
        if window != 'after_claim':
            entered = await waiting.blpop(gate + ':' + window + ':tool_entered', timeout=50)
            assert entered is not None, f'Original approval tool exitcode={producer.exitcode}'
            if not generation:
                a_id = next(r['approval_id'] for r in root.state['tool_results'] if r['input']['path'] == 'a.py')
                a = await submissions(p).submit(wire(p, p.h.task.id), a_id,
                    ApprovalDecisionRequest(decision='approved'), capabilities=dispatch_caps())
                before = active_originals(p)
                with pytest.raises(TaskDeferred, match='already owned'):
                    await continuations(p).claim(wire(p, a.id), worker_id='no-parallel-a', capabilities=dispatch_caps())
                assert before == active_originals(p)
            await waiting.rpush(gate + ':' + window + ':tool_release', 'continue')
        reached = await waiting.blpop(gate + ':' + window, timeout=50)
        assert reached is not None and reached[1] == window, f'Approval window={window} exitcode={producer.exitcode}'
        producer.kill()
        await asyncio.to_thread(producer.join, 10)
        assert not producer.is_alive() and producer.exitcode not in {None, 0}
        committed = window in {'repark_reply', 'before_redis_ack'}
        retained = committed or window in {'progress_reply', 'repark_transaction'}
        stored = await p.s.h.tasks.get(b.id)
        assert stored.status == ('completed' if committed else 'claimed' if window == 'after_claim' else 'running')
        assert stored.attempt_no == 1 and bool(stored.result_payload) is committed
        assert (await waiting.xpending(queue.stream, queue.group))['pending'] == 1
        assert await waiting.xlen(queue.stream) == 1
        effects = await waiting.lrange(p.s.h.prefix + ':approval-producer-effects', 0, -1)
        assert len(effects) == int(window != 'after_claim')
        assert len(p.requests) == (2 if generation and window != 'after_claim' else 1) and p.effects == []
        assert await p.s.h.tasks.get(p.h.task.id) == original_root
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(f'SELECT record FROM {p.s.d.runs._attempt_table} WHERE id=%s', (p.s.attempt.id,))
            actual = cur.fetchone()['record']
            assert actual['checkpoint_version'] == ((14 if generation else 8) if retained else 7)
            if retained:
                assert actual['checkpoint_payload']['initial_wait']['state_asset'] == root.model_dump(mode='json')
        async with asyncio.timeout(8):
            while await p.s.h.resources.list_active():
                await asyncio.sleep(.1)
        await p.s.h.resources.reap_expired()
        assert await p.s.h.resources.usage_snapshot() == {}
        original = facts(p), native_originals(p)
        assert await response(start('read_incompatible'), 'read_incompatible') == {'processed': 0}
        assert original == (facts(p), native_originals(p))
        read = await response(start('read'), 'read')
        assert read['processed'] == int(committed)
        assert original == (facts(p), native_originals(p))
        if committed:
            receipt = stored.result_payload['controlled_case_approval_repark']
            assert read['receipt'] == receipt
            await queue.enqueue(raw)
            assert await response(start('read'), 'read') == read
            assert original == (facts(p), native_originals(p))
            if generation:
                a = await submissions(p).submit(wire(p, p.h.task.id), receipt['batch'][0]['approval_id'],
                    ApprovalDecisionRequest(decision='approved'), capabilities=dispatch_caps())
            from redis import Redis as SyncRedis
            from tests import test_framework_chat_models as provider

            # Do not retain the patched C tool-call reply for the terminal
            # model response. Use the same original plain fixture template.
            reply = {'id': 'chatcmpl_process_terminal', 'object': 'chat.completion', 'created': 1,
                'model': 'fixture-model', 'choices': [{'index': 0, 'message': {'role': 'assistant', 'content': ''},
                    'finish_reason': 'stop'}], 'usage': {'prompt_tokens': 7, 'completion_tokens': 3, 'total_tokens': 10}}
            def formal_reply(transport):
                assert transport == 'openai_chat_completions'
                with SyncRedis.from_url(settings.database.redis_url) as sync:
                    last = json.loads(sync.lindex(p.s.h.prefix + ':approval-producer-effects', -1))
                formal = {'schema_version': 1, 'steps': [{'item_key': step.item.key, 'status': 'passed',
                    'summary': 'local independent Worker evidence', 'outputs': {},
                    'checks': [{'name': 'original fixture evidence', 'expected_path_tokens': [], 'operator': 'equals',
                        'observations': [{'call_id': last['call_id'],
                            'output_path_tokens': ['expectations', step.item.key]}]}]} for step in p.s.asset.context.steps]}
                result = deepcopy(reply)
                result['choices'][0]['message']['content'] = json.dumps(formal, ensure_ascii=False)
                return result
            monkeypatch.setattr(provider, '_reply', formal_reply)
            await queue.enqueue(wire(p, a.id))
            final = await response(start('finish', p.config.model_dump(mode='json'), wire(p, a.id)), 'finish')
            assert final['processed'] == 1
            detail = await p.s.d.runs.get_run(p.s.item.run_id)
            result, = detail.results
            assert result.status == 'passed' and result.id == final['receipt']['result_id']
            assert result.attempt_id == p.s.attempt.id
            assert len(p.requests) == (3 if generation else 2) and p.effects == []
            effects = [json.loads(s) for s in await waiting.lrange(p.s.h.prefix + ':approval-producer-effects', 0, -1)]
            assert [item['arguments']['path'] for item in effects] == (['a.py', 'c.py'] if generation else ['b.py', 'a.py'])
            assert len({item['call_id'] for item in effects}) == len({item['job_id'] for item in effects}) == 2
        else:
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                for lease in ('session', 'owner', 'formal'):
                    expire_lease(p, cur, lease)
            before = facts(p), native_originals(p)
            with pytest.raises(TaskDeferred):
                await continuations(p).claim(raw, worker_id='never-reclaim-original-b', capabilities=dispatch_caps())
            assert before == (facts(p), native_originals(p))
            if window != 'after_claim':
                observed = await continuations(p).observe_expired(raw, capabilities=replace(dispatch_caps(),
                    controlled_case_approval_expiry_observation_available=True))
                assert observed.status == 'recovery_required' and observed.attempt_id == stored.attempt_id
                assert observed.attempt_no == 1 and observed.result_payload is None
                before = facts(p), native_originals(p)
                assert await continuations(p).observe_expired(raw, capabilities=dispatch_caps()) == observed
                assert before == (facts(p), native_originals(p))
            if retained:
                asset = await progress(p).read(raw, capabilities=dispatch_caps())
                assert asset.schema_version == (2 if generation else 1)
        assert (await waiting.xpending(queue.stream, queue.group))['pending'] == int(not committed)
        assert await waiting.get(p.s.h.prefix + ':approval-producer-forbidden') is None
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                await asyncio.to_thread(child.join, 10)
                assert not child.is_alive()
        await waiting.aclose()
