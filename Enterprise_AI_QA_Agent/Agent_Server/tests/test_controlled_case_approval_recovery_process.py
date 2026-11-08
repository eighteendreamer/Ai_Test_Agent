"""Actual process loss around the existing approval settlement-only ports."""
import asyncio
from dataclasses import asdict
import json
import multiprocessing

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_assessment import approval_assessment_ready, approval_assessment
from tests.test_controlled_case_approval_recovery import lost_approval, admitted, protected, caps, service
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_projection_parts import checkpoint
from tests.test_controlled_case_recovery_settlement import expire
from tests.test_controlled_case_recovery_settlement_process import settlement_worker
from tests.test_controlled_case_settlement_recovery_process import admission_worker
from tests.test_controlled_case_settlement_dispatch_process import dispatch_worker
from tests.test_controlled_case_settlement_dispatch import queue_for
from src.schemas.controlled_case_settlement_recovery import settlement_recovery_task_id


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["after_claim", "inside_transaction", "after_commit"])
async def test_killed_approval_settlement_process_retains_original_producer_and_only_acks_committed_result(lost_approval, window):
    from redis.asyncio import Redis

    t, p = lost_approval, lost_approval.p
    _, task, raw = await admitted(t)
    original_raw = wire(p, t.a.id)
    before, original, native = protected(t), checkpoint(p), native_originals(p)
    messages = (await p.s.h.store.get_session(p.s.session.id)).messages
    ctx = multiprocessing.get_context("spawn")
    waiting = Redis.from_url(p.h.settings.database.redis_url, decode_responses=True, socket_timeout=65)
    gate = p.s.h.prefix + ":approval-recovery-kill"
    children = []
    def start(mode):
        child = ctx.Process(target=settlement_worker,
            args=(p.h.settings.model_dump(mode="json"), raw, original_raw, gate + ":" + mode, mode),
            kwargs={"approval_capabilities": asdict(caps(t))})
        children.append(child)
        child.start()
        return child
    async def join(child):
        await asyncio.to_thread(child.join, 10)
        assert not child.is_alive() and child.exitcode == 0
    try:
        producer = start(window)
        reached = await waiting.blpop(gate + ":" + window, timeout=40)
        assert reached is not None and reached[1] == window, f"Approval settlement producer exitcode={producer.exitcode}"
        producer.kill()
        await asyncio.to_thread(producer.join, 10)
        assert not producer.is_alive() and producer.exitcode not in {None, 0}
        committed = window == "after_commit"
        assert (await p.s.h.tasks.get(task.id)).status == ("completed" if committed else "claimed")
        assert len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == int(committed)
        assert protected(t) == before
        if not committed:
            expire(p)
            recovery = start("recover")
            recovered = await waiting.blpop(gate + ":recover", timeout=40)
            assert recovered is not None, f"Approval settlement recovery exitcode={recovery.exitcode}"
            await join(recovery)
        after = database_digest(p.s)
        reader = start("read")
        observed = await waiting.blpop(gate + ":read", timeout=40)
        assert observed is not None, f"Approval settlement reader exitcode={reader.exitcode}"
        await join(reader)
        receipt = json.loads(observed[1])
        item = await p.s.d.runs.get_item(p.s.item.id)
        assert item.result_id == receipt["result_id"] and receipt["origin_task_id"] == t.a.id
        assert receipt["origin_attempt_id"] == t.a.attempt_id and database_digest(p.s) == after
        assert protected(t) == before and native_originals(p) == native
        result = await p.s.d.runs.get_result(receipt["result_id"])
        assert result.model_dump(mode="json", include=set(type(t.assessment.completion).model_fields)) == t.assessment.completion.model_dump(mode="json")
        assert (await p.s.h.store.get_session(p.s.session.id)).messages == messages
        saved = checkpoint(p)
        for name in ("checkpoint_key", "checkpoint_version", "checkpoint_payload", "checkpoint_at"):
            assert getattr(saved, name) == getattr(original, name)
        assert len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == 1
        assert (await p.s.h.tasks.get(task.id)).attempt_no == (1 if committed else 2)
        assert len(p.requests) == 2 and len(p.effects) == 1
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                await asyncio.to_thread(child.join, 10)
                assert not child.is_alive()
        await waiting.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["inside_transaction", "after_commit"])
async def test_approval_admission_process_loss_is_atomic_and_fresh_disabled_writer_only_reuses(lost_approval, window):
    from redis.asyncio import Redis

    t, p = lost_approval, lost_approval.p
    raw = wire(p, t.a.id)
    original, native, all_before = protected(t), native_originals(p), database_digest(p.s)
    identity = settlement_recovery_task_id(t.a.id, t.a.attempt_id)
    context = multiprocessing.get_context("spawn")
    waiting = Redis.from_url(p.h.settings.database.redis_url, decode_responses=True, socket_timeout=65)
    children = []
    gate = p.s.h.prefix + ":approval-admission-kill"
    def start(mode):
        child = context.Process(target=admission_worker,
            args=(p.h.settings.model_dump(mode="json"), raw, gate + ":" + mode, mode),
            kwargs={"approval_capabilities": asdict(caps(t))})
        children.append(child)
        child.start()
        return child
    try:
        child = start(window)
        reached = await waiting.blpop(gate + ":" + window, timeout=40)
        assert reached is not None and reached[1] == window, f"Approval admission exitcode={child.exitcode}"
        child.kill()
        await asyncio.to_thread(child.join, 10)
        assert not child.is_alive() and child.exitcode not in {None, 0}
        committed = window == "after_commit"
        with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT id FROM {p.s.h.tasks._tasks} WHERE id=%s", (identity,))
            assert len(cur.fetchall()) == int(committed)
            cur.execute(f"SELECT id FROM {p.h.settings.database.postgres_task_outbox_table} WHERE payload->>'task_id'=%s", (identity,))
            assert len(cur.fetchall()) == int(committed)
            cur.execute(f"SELECT id FROM {p.h.settings.database.postgres_event_table} WHERE type='test_run.case_settlement_admitted'")
            assert len(cur.fetchall()) == int(committed)
        if not committed:
            assert database_digest(p.s) == all_before
        assert protected(t) == original and native_originals(p) == native
        task = await service(t).ensure(raw, capabilities=caps(t))
        before_read = database_digest(p.s)
        reader = start("read")
        observed = await waiting.blpop(gate + ":read", timeout=40)
        assert observed is not None, f"Approval admission reader exitcode={reader.exitcode}"
        await asyncio.to_thread(reader.join, 10)
        assert not reader.is_alive() and reader.exitcode == 0
        assert json.loads(observed[1]) == task.model_dump(mode="json")
        assert task.id == identity and task.status == "queued" and task.attempt_id is None
        assert database_digest(p.s) == before_read and protected(t) == original
        assert (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
        assert len(p.requests) == 2 and len(p.effects) == 1
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                await asyncio.to_thread(child.join, 10)
                assert not child.is_alive()
        await waiting.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["after_claim", "inside_transaction", "before_ack"])
async def test_real_approval_redis_worker_loss_keeps_pel_until_only_scoped_result_is_recovered(lost_approval, window):
    from redis.asyncio import Redis

    t, p = lost_approval, lost_approval.p
    _, task, raw = await admitted(t)
    queue = await queue_for(p, raw)
    before, native, original = protected(t), native_originals(p), checkpoint(p)
    settings = p.h.settings.model_copy(deep=True)
    settings.orchestration.resource_default_lease_seconds = 2
    p.s.h.resources._cleanup_stream = p.s.h.prefix + ":cleanup"
    waiting = Redis.from_url(settings.database.redis_url, decode_responses=True, socket_timeout=65)
    gate = p.s.h.prefix + ":approval-dispatch-kill"
    context, children = multiprocessing.get_context("spawn"), []
    def start(mode):
        child = context.Process(target=dispatch_worker,
            args=(settings.model_dump(mode="json"), p.s.h.prefix, gate + ":" + mode, mode),
            kwargs={"approval_capabilities": asdict(caps(t))})
        children.append(child)
        child.start()
        return child
    async def completed(mode):
        child = start(mode)
        observed = await waiting.blpop(gate + ":" + mode, timeout=40)
        assert observed is not None and observed[1] == "1", f"Approval Dispatcher {mode} exitcode={child.exitcode}"
        await asyncio.to_thread(child.join, 10)
        assert not child.is_alive() and child.exitcode == 0
    try:
        producer = start(window)
        reached = await waiting.blpop(gate + ":" + window, timeout=40)
        assert reached is not None and reached[1] == window, f"Approval Dispatcher producer exitcode={producer.exitcode}"
        producer.kill()
        await asyncio.to_thread(producer.join, 10)
        assert not producer.is_alive() and producer.exitcode not in {None, 0}
        committed = window == "before_ack"
        assert (await p.s.h.tasks.get(task.id)).status == ("completed" if committed else "claimed")
        assert len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == int(committed)
        assert (await p.s.h.redis.xpending(queue.stream, queue.group))["pending"] == 1
        assert await p.s.h.redis.xlen(queue.stream) == 1 and protected(t) == before
        async with asyncio.timeout(8):
            while await p.s.h.resources.list_active():
                await asyncio.sleep(.1)
        await p.s.h.resources.reap_expired()
        assert await p.s.h.resources.usage_snapshot() == {}
        if not committed:
            expire(p)
            await asyncio.sleep(.35)
            await completed("recover")
            assert (await p.s.h.tasks.get(task.id)).attempt_no == 2
            await queue.enqueue(raw)
        snapshot = database_digest(p.s)
        await asyncio.sleep(.35)
        await completed("read")
        assert database_digest(p.s) == snapshot and protected(t) == before and native_originals(p) == native
        assert (await p.s.h.redis.xpending(queue.stream, queue.group))["pending"] == 0
        assert await p.s.h.resources.list_active() == []
        assert len((await p.s.d.runs.get_run(p.s.item.run_id)).results) == 1
        assert (await p.s.h.tasks.get(task.id)).attempt_no == (1 if committed else 2)
        saved = checkpoint(p)
        for name in ("checkpoint_key", "checkpoint_version", "checkpoint_payload", "checkpoint_at"):
            assert getattr(saved, name) == getattr(original, name)
        assert len(p.requests) == 2 and len(p.effects) == 1
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                await asyncio.to_thread(child.join, 10)
                assert not child.is_alive()
        await waiting.aclose()


@pytest.mark.parametrize("approval", [False, True])
@pytest.mark.parametrize("admission", [False, True])
@pytest.mark.parametrize("writer", [False, True])
def test_shared_process_ports_preserve_explicit_scope_without_database_or_graph_execution(approval, admission, writer):
    from src.core.config import get_settings
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
    from src.runtime.postgres_session_store import PostgresSessionStore
    from tests.controlled_case_recovery_process_ports import process_ports

    settings = get_settings().model_copy(deep=True)
    tasks = PostgresAgentTaskStore(settings, PostgresSessionStore(settings))
    values = asdict(FrameworkWorkerCapabilities("a" * 64, False)) if approval else None
    port, capabilities, source_options = process_ports(settings, tasks, values, admission=admission, writer=writer)
    assert capabilities.controlled_case_settlement_admission_available is (admission and writer)
    assert capabilities.controlled_case_settlement_available is (not admission and writer)
    assert capabilities.controlled_case_approval_settlement_recovery_available is (approval and writer)
    assert bool(source_options) is approval and port._tasks is tasks
    if approval:
        reader = source_options["controlled_case_reader"]
        assert reader._tasks is tasks and reader._capabilities is capabilities
        assert reader._approval_continuations._tasks is tasks
        assert reader._approval_continuations._submission._waits._projection._sessions is tasks._sessions
    assert not capabilities.controlled_case_available and not capabilities.controlled_case_approval_settlement_available
