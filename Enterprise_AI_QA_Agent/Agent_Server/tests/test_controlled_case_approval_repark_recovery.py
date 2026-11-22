"""Recovery contract for a real killed B with retained, unparked progress."""
from dataclasses import asdict, replace
import asyncio
import json
import multiprocessing
from uuid import uuid4

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.controlled_case_settlement_recovery import ControlledCaseSettlementRecovery
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
from src.runtime.redis_task_worker import RedisTaskWorker
from src.schemas.framework_approval import approval_value_hash
from src.schemas.session import ApprovalDecisionRequest
from tests import test_controlled_case_approval_producer_process as producer
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_framework_chat_models import TRANSPORTS
from tests.test_controlled_case_approval_dispatch import dispatch_caps
from tests.test_controlled_case_approval_claim import wire, implementation as continuations
from tests.test_controlled_case_approval_repark import implementation as reparks
from tests.test_controlled_case_approval_runtime import ports
from tests.test_controlled_case_approval_submission import implementation as submissions
from tests.test_controlled_case_approval_progress import implementation as progress
from tests.test_controlled_case_approval_wait import facts
from tests.test_controlled_case_settlement_dispatch_process import dispatch_worker
from tests.test_controlled_case_recovery_settlement import expire


def _assert_pending_transport(p, transport):
    expected_path = {
        "openai_chat_completions": "/v1/chat/completions",
        "openai_responses": "/v1/responses",
        "anthropic_messages": "/v1/messages",
        "google_gemini_generate_content": "/v1beta/models/fixture-model:generateContent",
    }[transport]
    assert p.config.transport == transport
    assert p.requests[0]["path"].split("?", 1)[0] == expected_path


@pytest.mark.asyncio
@pytest.mark.parametrize(("transport", "pending_formal"), [
    ("openai_chat_completions", {}),
    ("openai_chat_completions", {"single_tool": True}),
    *[(transport, {"transport": transport}) for transport in TRANSPORTS[1:]],
], indirect=["pending_formal"])
async def test_killed_b_with_retained_progress_admits_only_repark_recovery(
        pending_formal, monkeypatch, caplog, transport):
    p = pending_formal
    _assert_pending_transport(p, transport)
    await producer.test_original_b_producer_kill_retains_decision_pel_and_only_acks_actual_parking(
        p, monkeypatch, "progress_reply")
    b, = [task for task in await p.s.h.tasks.list_session(p.s.session.id)
        if task.operation == "case_approval" and task.status == "recovery_required"]
    caps = replace(dispatch_caps(), controlled_case_settlement_admission_available=True,
        controlled_case_settlement_available=True, controlled_case_repark_admission_available=True,
        controlled_case_approval_settlement_recovery_available=True)
    original = facts(p), native_originals(p)
    root_task = await p.s.h.tasks.get(p.h.task.id)
    root_wait = root_task.result_payload["controlled_case_approval_wait"]
    original_tasks = await p.s.h.tasks.list_session(p.s.session.id)
    original_run = await p.s.d.runs.get_run(p.s.item.run_id)
    queue = RedisTaskQueue(p.s.h.settings.database.redis_url,
        stream=p.s.h.settings.orchestration.agent_task_v2_stream, group="scoped-settlement", client=p.s.h.redis)
    await queue.connect()
    original_stream = await p.s.h.redis.xrange(queue.stream)
    original_pending = [(row["message_id"], row["consumer"], row["times_delivered"])
        for row in await queue.pending()]
    with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
        original_rows = {}
        for table, condition, value in (
            (p.s.h.tasks._tasks, "id IN (%s,%s)", (p.h.task.id, b.id)),
            (p.s.h.tasks._attempts, "task_id IN (%s,%s)", (p.h.task.id, b.id)),
            (p.s.h.tasks._tasks + "_runtime", "binding_id=%s", (p.s.binding.binding_id,)),
        ):
            placeholders = value if isinstance(value, tuple) else (value,)
            cur.execute(f"SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text),'[]'::jsonb) AS rows "
                f"FROM {table} t WHERE {condition}", placeholders)
            original_rows[table] = cur.fetchone()["rows"]
    asset = await progress(p).read(wire(p, b.id), capabilities=caps)
    assert asset.task_id == b.id and asset.attempt_id == b.attempt_id
    service = ControlledCaseSettlementRecovery(p.s.h.tasks, controlled_case_reader=ControlledCaseResultReader(
        p.s.h.tasks, approval_continuations=continuations(p), capabilities=caps))
    resource_usage = await p.s.h.resources.usage_snapshot()
    from src.schemas.runtime_binding import RuntimeExecutionOwner

    def forbidden_owner(*args, **kwargs):
        pytest.fail("Repark admission/claim cannot construct a graph execution owner")

    monkeypatch.setattr(RuntimeExecutionOwner, "__init__", forbidden_owner)
    admitted = await service.ensure(wire(p, b.id), capabilities=caps)
    assert admitted.operation == "case_settle" and admitted.parent_task_id == b.id
    assert admitted.status == "queued" and admitted.attempt_no == 0
    stored = await p.s.h.tasks.get(admitted.id)
    with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT input_payload FROM {p.s.h.tasks._tasks} WHERE id=%s", (admitted.id,))
        payload = cur.fetchone()["input_payload"]
        proof = payload["case_settlement_admission"]
        cur.execute(f"SELECT payload FROM {p.s.h.settings.database.postgres_task_outbox_table} WHERE event_key=%s",
            ("agent_turn:" + admitted.id,))
        command = cur.fetchone()["payload"]
        cur.execute(f"SELECT count(*) AS count FROM {p.s.h.settings.database.postgres_task_outbox_table} WHERE event_key=%s",
            ("agent_turn:" + admitted.id,))
        outbox_count = cur.fetchone()["count"]
        cur.execute(f"SELECT payload FROM {p.s.h.settings.database.postgres_event_table} "
            "WHERE type='test_run.case_repark_admitted' AND payload->>'task_id'=%s", (admitted.id,))
        event, = cur.fetchall()
    assert set(payload) == {"case_settlement_admission"}
    assert proof["scope"] == "controlled_case_repark_admission_only"
    assert proof["root_task_id"] == p.h.task.id
    assert proof["root_wait_sha256"] == root_wait["receipt_sha256"]
    assert proof["progress_asset_sha256"] == asset.asset_sha256
    batch = (asset.batch if hasattr(asset, "batch") else tuple(entry for entry in root_wait["batch"]
        if entry["approval_id"] != b.reference_id))
    values = [entry.model_dump(mode="json") if hasattr(entry, "model_dump") else entry for entry in batch]
    assert proof["pending_batch_sha256"] == approval_value_hash(values)
    assert "assessment_sha256" not in proof and "application_commit_sha256" not in proof
    assert outbox_count == 1
    assert event["payload"]["scope"] == proof["scope"]
    assert event["payload"]["admission_sha256"] == proof["asset_sha256"]
    assert command["case_settlement_reference"]["schema_version"] == 2
    assert command["case_settlement_reference"]["scope"] == "controlled_case_repark_reference_only"
    assert command.get("case_execution_input") is None and command.get("case_execution_reference") is None
    assert await service.ensure(wire(p, b.id), capabilities=caps) == admitted
    assert await p.s.h.tasks.get(admitted.id) == stored
    assert await p.s.h.tasks.get(b.id) == b
    current_tasks = {task.id: task for task in await p.s.h.tasks.list_session(p.s.session.id)}
    assert all(current_tasks[task.id] == task for task in original_tasks)
    assert await p.s.d.runs.get_run(p.s.item.run_id) == original_run
    assert native_originals(p) == original[1]
    delivery = wire(p, admitted.id)
    worker_queue = RedisTaskQueue(p.s.h.settings.database.redis_url,
        stream=p.s.h.settings.orchestration.agent_task_v2_stream,
        group="repark-admission-" + uuid4().hex, client=p.s.h.redis)
    await worker_queue.connect()
    await p.s.h.redis.xgroup_setid(worker_queue.stream, worker_queue.group, "$")
    assert await p.s.h.redis.xrange(worker_queue.stream) == original_stream
    message_id = await worker_queue.enqueue(delivery)
    dispatcher = AgentTaskDispatcher(p.s.h.settings, p.s.h.tasks, p.s.h.sessions, p.s.h.resources,
        framework_capabilities=caps, controlled_case_settlements=service)
    observed_deliveries = []

    async def handle_delivery(item):
        observed_deliveries.append(item)
        return await dispatcher.handle_v2(item, worker_id="repark-writer-unavailable")

    worker = RedisTaskWorker(worker_queue, consumer="repark-writer-unavailable",
        handler=handle_delivery,
        block_ms=0, max_retries=0)
    caplog.set_level("WARNING", logger="src.runtime.controlled_case_recovery_settlement")
    assert await worker.run_once() == 0
    assert await p.s.h.redis.xrange(worker_queue.stream) == [*original_stream,
        (message_id, {"payload": json.dumps(delivery, ensure_ascii=False, separators=(",", ":"))})]
    pending, = await worker_queue.pending()
    assert pending["message_id"] == message_id and pending["consumer"] == "repark-writer-unavailable"
    assert len(observed_deliveries) == 1
    assert observed_deliveries[0].message_id == message_id
    assert observed_deliveries[0].payload == delivery and observed_deliveries[0].retry_count == 0
    assert await p.s.h.redis.xlen(worker_queue.stream + ":dead_letter") == 0
    record, = [item for item in caplog.records
        if item.message == "controlled_case_recovery_settlement_rejected"]
    assert record.defer_reason == "framework_case_repark_writer_unavailable"
    assert await p.s.h.tasks.get(admitted.id) == stored
    assert await p.s.h.tasks.get(b.id) == b
    assert await p.s.d.runs.get_run(p.s.item.run_id) == original_run
    assert await p.s.h.resources.usage_snapshot() == resource_usage
    current_by_id = {task.id: task for task in await p.s.h.tasks.list_session(p.s.session.id)}
    assert len(current_by_id) == len(original_tasks) + 1
    assert all(current_by_id[task.id] == task for task in original_tasks)
    assert current_by_id[stored.id] == stored
    assert await p.s.h.redis.xrange(queue.stream) == [*original_stream,
        (message_id, {"payload": json.dumps(delivery, ensure_ascii=False, separators=(",", ":"))})]
    assert [(row["message_id"], row["consumer"], row["times_delivered"])
        for row in await queue.pending()] == original_pending
    with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
        current_rows = {}
        for table, condition, value in (
            (p.s.h.tasks._tasks, "id IN (%s,%s)", (p.h.task.id, b.id)),
            (p.s.h.tasks._attempts, "task_id IN (%s,%s)", (p.h.task.id, b.id)),
            (p.s.h.tasks._tasks + "_runtime", "binding_id=%s", (p.s.binding.binding_id,)),
        ):
            placeholders = value if isinstance(value, tuple) else (value,)
            cur.execute(f"SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text),'[]'::jsonb) AS rows "
                f"FROM {table} t WHERE {condition}", placeholders)
            current_rows[table] = cur.fetchone()["rows"]
    assert current_rows == original_rows


@pytest.mark.asyncio
@pytest.mark.parametrize(("transport", "pending_formal"), [
    (transport, {"transport": transport}) for transport in TRANSPORTS], indirect=["pending_formal"])
async def test_recovery_writer_parks_retained_progress_without_rewriting_expired_producer(
        pending_formal, monkeypatch, transport):
    p = pending_formal
    _assert_pending_transport(p, transport)
    await producer.test_original_b_producer_kill_retains_decision_pel_and_only_acks_actual_parking(
        p, monkeypatch, "progress_reply")
    b, = [task for task in await p.s.h.tasks.list_session(p.s.session.id)
        if task.operation == "case_approval" and task.status == "recovery_required"]
    original_native = native_originals(p)
    original_messages = (await p.s.h.store.get_session(p.s.session.id)).messages
    caps = replace(dispatch_caps(), controlled_case_settlement_admission_available=True,
        controlled_case_settlement_available=True, controlled_case_repark_admission_available=True,
        controlled_case_repark_writer_available=True,
        controlled_case_approval_settlement_recovery_available=True)
    service = ControlledCaseSettlementRecovery(p.s.h.tasks, controlled_case_reader=ControlledCaseResultReader(
        p.s.h.tasks, approval_continuations=continuations(p), capabilities=caps))
    admission = await service.ensure(wire(p, b.id), capabilities=caps)
    lease = await service.claim(wire(p, admission.id), worker_id="repark-recovery-writer", capabilities=caps)

    receipt = await service.complete(lease, capabilities=caps)

    with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT type,payload FROM {p.s.h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND type IN ('test_run.case_recovery_approval_reparked', "
            "'test_run.case_repark_recovered') ORDER BY event_sequence", (p.s.session.id,))
        parking_events = cur.fetchall()
    assert [event["type"] for event in parking_events] == ["test_run.case_recovery_approval_reparked"]
    assert parking_events[0]["payload"]["wait_sha256"] == receipt.receipt_sha256
    assert receipt.scope == "controlled_case_recovery_approval_repark_only"
    assert receipt.origin_task_id == p.h.task.id and receipt.origin_attempt_id == p.h.task.attempt_id
    assert receipt.producer_task_id == b.id and receipt.producer_attempt_id == b.attempt_id
    assert receipt.task_id == admission.id and receipt.attempt_id == lease.attempt_id
    assert (await p.s.h.tasks.get(b.id)) == b
    settled = await p.s.h.tasks.get(admission.id)
    assert settled.status == "completed" and settled.result_status == "waiting_approval"
    assert settled.result_payload["case_recovery_settlement_receipt"] == receipt.model_dump(mode="json")
    reused = await service.ensure(wire(p, b.id), capabilities=caps)
    assert (reused.id, reused.status, reused.attempt_id, reused.result_status, reused.result_payload) == (
        settled.id, settled.status, settled.attempt_id, settled.result_status, settled.result_payload)
    item = await p.s.d.runs.get_item(p.s.item.id)
    assert item.status == "waiting_approval" and item.result_id is None
    assert item.attempt_no == p.s.attempt.attempt_no
    assert native_originals(p) == original_native
    assert (await p.s.h.store.get_session(p.s.session.id)).messages == original_messages

    acknowledged = await service.acknowledge(wire(p, admission.id), capabilities=caps)
    assert acknowledged == receipt
    assert await service.acknowledge(wire(p, admission.id), capabilities=caps) == receipt
    assert await p.s.h.tasks.get(admission.id) == settled
    assert await p.s.d.runs.get_item(p.s.item.id) == item


@pytest.mark.asyncio
@pytest.mark.parametrize(("transport", "pending_formal"), [
    (transport, {"transport": transport}) for transport in TRANSPORTS], indirect=["pending_formal"])
async def test_recovery_parking_transaction_kill_rolls_back_before_original_delivery_reclaims(
        pending_formal, monkeypatch, transport):
    from redis.asyncio import Redis

    p = pending_formal
    _assert_pending_transport(p, transport)
    await producer.test_original_b_producer_kill_retains_decision_pel_and_only_acks_actual_parking(
        p, monkeypatch, "progress_reply")
    b, = [task for task in await p.s.h.tasks.list_session(p.s.session.id)
        if task.operation == "case_approval" and task.status == "recovery_required"]
    caps = replace(dispatch_caps(), controlled_case_settlement_admission_available=True,
        controlled_case_settlement_available=True, controlled_case_repark_admission_available=True,
        controlled_case_repark_writer_available=True,
        controlled_case_approval_settlement_recovery_available=True)
    service = ControlledCaseSettlementRecovery(p.s.h.tasks, controlled_case_reader=ControlledCaseResultReader(
        p.s.h.tasks, approval_continuations=continuations(p), capabilities=caps))
    admission = await service.ensure(wire(p, b.id), capabilities=caps)
    original_item = await p.s.d.runs.get_item(p.s.item.id)
    original_messages = (await p.s.h.store.get_session(p.s.session.id)).messages
    original_native = native_originals(p)
    original_facts = facts(p)
    original_requests = len(p.requests)
    effect_key = p.s.h.prefix + ":approval-producer-effects"
    original_effects = await p.s.h.redis.lrange(effect_key, 0, -1)

    group = "repark-transaction-" + uuid4().hex
    queue = RedisTaskQueue(p.s.h.settings.database.redis_url,
        stream=p.s.h.settings.orchestration.agent_task_v2_stream, group=group, client=p.s.h.redis)
    await queue.connect()
    await p.s.h.redis.xgroup_setid(queue.stream, group, "$")
    message_id = await queue.enqueue(wire(p, admission.id))
    stream_length = await p.s.h.redis.xlen(queue.stream)
    settings = p.s.h.settings.model_copy(deep=True)
    settings.orchestration.resource_default_lease_seconds = 2
    p.s.h.resources._cleanup_stream = p.s.h.prefix + ":cleanup"
    gate = p.s.h.prefix + ":repark-transaction-kill:" + uuid4().hex
    waiting = Redis.from_url(settings.database.redis_url, decode_responses=True, socket_timeout=65)
    context, children = multiprocessing.get_context("spawn"), []
    writer_caps = asdict(caps)

    def start(mode, capability_data):
        child = context.Process(target=dispatch_worker,
            args=(settings.model_dump(mode="json"), p.s.h.prefix, gate + ":" + mode, mode),
            kwargs={"approval_capabilities": capability_data, "queue_group": group})
        children.append(child)
        child.start()
        return child

    try:
        writer = start("repark_transaction", writer_caps)
        async with asyncio.timeout(50):
            reached = await waiting.blpop(gate + ":repark_transaction", timeout=10)
            while reached is None and writer.is_alive():
                reached = await waiting.blpop(gate + ":repark_transaction", timeout=10)
        assert reached is not None and reached[1] == "repark_transaction", f"Writer exitcode={writer.exitcode}"
        writer.kill()
        await asyncio.to_thread(writer.join, 10)
        assert not writer.is_alive() and writer.exitcode not in {None, 0}

        interrupted = await p.s.h.tasks.get(admission.id)
        assert interrupted.status == "claimed" and interrupted.result_status is None
        assert interrupted.attempt_no == 1 and interrupted.result_payload is None
        assert await p.s.d.runs.get_item(p.s.item.id) == original_item
        assert await p.s.h.tasks.get(b.id) == b
        pending, = await queue.pending()
        assert pending["message_id"] == message_id
        assert pending["consumer"] == "isolated-dispatch-repark_transaction"
        assert pending["times_delivered"] == 1
        assert await p.s.h.redis.xlen(queue.stream) == stream_length
        assert (await p.s.h.store.get_session(p.s.session.id)).messages == original_messages
        assert native_originals(p) == original_native
        assert facts(p)[1] == original_facts[1]
        assert len(p.requests) == original_requests
        assert await p.s.h.redis.lrange(effect_key, 0, -1) == original_effects
        with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT type FROM {p.s.h.settings.database.postgres_event_table} "
                "WHERE session_id=%s AND type='test_run.case_recovery_approval_reparked'", (p.s.session.id,))
            assert cur.fetchall() == []
            cur.execute(f"SELECT status,attempt_no FROM {p.s.h.tasks._attempts} WHERE task_id=%s "
                "ORDER BY attempt_no", (admission.id,))
            assert cur.fetchall() == [{"status": "claimed", "attempt_no": 1}]
            cur.execute(f"SELECT type,payload->'framework_worker_activity'->>'attempt_id' AS attempt_id "
                f"FROM {p.s.h.settings.database.postgres_event_table} WHERE session_id=%s "
                "AND payload->>'task_id'=%s AND type IN ('agent_task.claimed','agent_task.completed') "
                "ORDER BY event_sequence", (p.s.session.id, admission.id))
            assert cur.fetchall() == [{"type": "agent_task.claimed", "attempt_id": interrupted.attempt_id}]

        async with asyncio.timeout(8):
            while await p.s.h.resources.list_active():
                await asyncio.sleep(0.1)
        await p.s.h.resources.reap_expired()
        # The killed settlement attempt's formal turn lease must expire before
        # the existing admission reader permits another owner to claim it.
        expire(p)
        from src.runtime.controlled_case_repark_recovery import ControlledCaseReparkSource
        from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction

        with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
            configure_runtime_owner_transaction(cur, p.s.h.settings)
            original_delivery = service._original_delivery(cur, b.id, caps)
            source, _ = service._read_source(cur, original_delivery, caps)
        assert isinstance(source, ControlledCaseReparkSource)
        await asyncio.sleep(0.35)
        recovered = start("recover", writer_caps)
        async with asyncio.timeout(50):
            done = await waiting.blpop(gate + ":recover", timeout=10)
            while done is None and recovered.is_alive():
                done = await waiting.blpop(gate + ":recover", timeout=10)
        assert done is not None and done[1] == "1", f"Recovery Worker exitcode={recovered.exitcode}"
        await asyncio.to_thread(recovered.join, 10)
        assert not recovered.is_alive() and recovered.exitcode == 0

        settled = await p.s.h.tasks.get(admission.id)
        assert settled.status == "completed" and settled.result_status == "waiting_approval"
        assert settled.attempt_no == 2
        receipt = settled.result_payload["case_recovery_settlement_receipt"]
        assert (await service.acknowledge(wire(p, admission.id), capabilities=caps)).model_dump(mode="json") == receipt
        parked_item = await p.s.d.runs.get_item(p.s.item.id)
        assert parked_item.status == "waiting_approval" and parked_item.result_id is None
        assert parked_item.attempt_no == original_item.attempt_no
        assert await p.s.h.tasks.get(b.id) == b
        assert (await p.s.h.store.get_session(p.s.session.id)).messages == original_messages
        assert native_originals(p) == original_native
        assert facts(p)[1] == original_facts[1]
        assert len(p.requests) == original_requests
        assert await p.s.h.redis.lrange(effect_key, 0, -1) == original_effects
        assert await queue.pending() == []
        with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT type,payload FROM {p.s.h.settings.database.postgres_event_table} "
                "WHERE session_id=%s AND type='test_run.case_recovery_approval_reparked' ORDER BY event_sequence",
                (p.s.session.id,))
            events = cur.fetchall()
            assert len(events) == 1 and events[0]["payload"]["wait_sha256"] == receipt["receipt_sha256"]
            cur.execute(f"SELECT type,payload->'framework_worker_activity'->>'attempt_id' AS attempt_id "
                f"FROM {p.s.h.settings.database.postgres_event_table} WHERE session_id=%s "
                "AND payload->>'task_id'=%s AND type IN ('agent_task.claimed','agent_task.completed') "
                "ORDER BY event_sequence", (p.s.session.id, admission.id))
            assert cur.fetchall() == [
                {"type": "agent_task.claimed", "attempt_id": interrupted.attempt_id},
                {"type": "agent_task.claimed", "attempt_id": settled.attempt_id},
                {"type": "agent_task.completed", "attempt_id": settled.attempt_id}]
            cur.execute(f"SELECT status,attempt_no FROM {p.s.h.tasks._attempts} WHERE task_id=%s "
                "ORDER BY attempt_no", (admission.id,))
            assert cur.fetchall() == [
                {"status": "interrupted", "attempt_no": 1}, {"status": "completed", "attempt_no": 2}]
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                await asyncio.to_thread(child.join, 10)
                assert not child.is_alive()
        await waiting.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{}], indirect=True)
async def test_recovery_parked_batch_accepts_and_continues_original_sibling(pending_formal, monkeypatch):
    p = pending_formal
    await producer.test_original_b_producer_kill_retains_decision_pel_and_only_acks_actual_parking(
        p, monkeypatch, "progress_reply")
    b, = [task for task in await p.s.h.tasks.list_session(p.s.session.id)
        if task.operation == "case_approval" and task.status == "recovery_required"]
    caps = replace(dispatch_caps(), controlled_case_settlement_admission_available=True,
        controlled_case_settlement_available=True, controlled_case_repark_admission_available=True,
        controlled_case_repark_writer_available=True,
        controlled_case_approval_settlement_recovery_available=True)
    service = ControlledCaseSettlementRecovery(p.s.h.tasks, controlled_case_reader=ControlledCaseResultReader(
        p.s.h.tasks, approval_continuations=continuations(p), capabilities=caps))
    admission = await service.ensure(wire(p, b.id), capabilities=caps)
    lease = await service.claim(wire(p, admission.id), worker_id="repark-continuation-writer", capabilities=caps)
    receipt = await service.complete(lease, capabilities=caps)
    assert await service.acknowledge(wire(p, admission.id), capabilities=caps) == receipt

    original_root = await p.s.h.tasks.get(p.h.task.id)
    original_run = await p.s.d.runs.get_run(p.s.item.run_id)
    original_item = await p.s.d.runs.get_item(p.s.item.id)
    decision = await submissions(p).submit(wire(p, p.h.task.id), receipt.batch[0].approval_id,
        ApprovalDecisionRequest(decision="approved"), capabilities=caps)
    sibling = await continuations(p).claim(wire(p, decision.id), worker_id="repark-current-sibling", capabilities=caps)
    assert sibling.runtime_owner.owner_epoch == receipt.owner_epoch + 1
    assert sibling.runtime_owner.controlled_case_lease.run_item_execution_attempt_id == p.s.attempt.id
    assert sibling.runtime_owner.controlled_case_lease.attempt_no == original_item.attempt_no
    prepared_input, current = await continuations(p).prepare_runtime(sibling, capabilities=caps)
    assert prepared_input == p.s.asset
    assert current.asset_sha256 == receipt.state_asset_sha256
    assert current.state["tool_results"][1]["input"] == {"path": "b.py"}
    assert current.state["tool_results"][1]["status"] == "completed"

    runtime, worker = ports(p, caps=caps, continuation=continuations(p))
    runtime._approval_reparks = reparks(p)
    result = await runtime.execute(sibling, executor=worker,
        resource_id="repark-recovered-original-sibling", fencing_token=3)

    assert result.graph_outcome.native_terminal is not None and not result.graph_outcome.native_interrupts
    assert result.result_asset is not None and result.result_asset.task_id == sibling.id
    assert result.result_asset.attempt_id == sibling.attempt_id
    assert result.result_asset.run_item_execution_attempt_id == p.s.attempt.id
    effects = [json.loads(value) for value in await p.s.h.redis.lrange(
        p.s.h.prefix + ":approval-producer-effects", 0, -1)]
    assert len(effects) == 1 and effects[0]["arguments"]["path"] == "b.py"
    assert len(p.effects) == 1 and p.effects[0][0]["path"] == "a.py"
    assert len(p.requests) == 2
    assert await p.s.h.tasks.get(b.id) == b
    assert await p.s.h.tasks.get(p.h.task.id) == original_root
    assert (await p.s.h.tasks.get(decision.id)).status == "running"
    final = await p.s.d.runs.get_run(p.s.item.run_id)
    assert final.results == [] and len(final.attempts) == len(original_run.attempts)
    attempt, = [record for record in final.attempts if record.id == p.s.attempt.id]
    assert attempt.status == "running" and attempt.attempt_no == original_item.attempt_no
    assert [record["status"] for record in result.result_asset.runtime_result.state["tool_results"]] == [
        "completed", "completed"]


@pytest.mark.asyncio
@pytest.mark.parametrize(("transport", "pending_formal"), [
    ("openai_chat_completions", {"third_tool": True}),
    *[(transport, {"transport": transport, "third_tool": True}) for transport in TRANSPORTS[1:]],
], indirect=["pending_formal"])
async def test_retained_progress_without_recovery_parking_receipt_rejects_sibling_decision(
        pending_formal, monkeypatch, transport):
    p = pending_formal
    _assert_pending_transport(p, transport)
    await producer.test_original_b_producer_kill_retains_decision_pel_and_only_acks_actual_parking(
        p, monkeypatch, "progress_reply")
    b, = [task for task in await p.s.h.tasks.list_session(p.s.session.id)
        if task.operation == "case_approval" and task.status == "recovery_required"]
    caps = replace(dispatch_caps(), controlled_case_settlement_admission_available=True,
        controlled_case_settlement_available=True, controlled_case_repark_admission_available=True,
        controlled_case_repark_writer_available=True,
        controlled_case_approval_settlement_recovery_available=True)
    original_tasks = await p.s.h.tasks.list_session(p.s.session.id)
    original_run = await p.s.d.runs.get_run(p.s.item.run_id)
    original_facts, original_native = facts(p), native_originals(p)
    root_wait = (await p.s.h.tasks.get(p.h.task.id)).result_payload["controlled_case_approval_wait"]
    approvals = {approval.id: approval for approval in await p.s.h.store.list_approvals(p.s.session.id)}
    sibling, = [entry for entry in root_wait["batch"] if entry["approval_id"] != b.reference_id
        and approvals[entry["approval_id"]].status.value == "pending"]
    assert await p.s.h.tasks.get(b.id) == b

    with pytest.raises(FrameworkApprovalRecoveryRequired, match="no completed scoped receipt"):
        await submissions(p).submit(wire(p, p.h.task.id), sibling["approval_id"],
            ApprovalDecisionRequest(decision="approved"), capabilities=caps)

    assert await p.s.h.tasks.list_session(p.s.session.id) == original_tasks
    assert await p.s.d.runs.get_run(p.s.item.run_id) == original_run
    assert facts(p) == original_facts
    assert native_originals(p) == original_native
    assert await p.s.h.tasks.get(b.id) == b


@pytest.mark.asyncio
@pytest.mark.parametrize(("transport", "pending_formal"), [
    (transport, {"transport": transport}) for transport in TRANSPORTS], indirect=["pending_formal"])
async def test_recovery_parking_commit_before_redis_ack_is_reconciled_read_only(
        pending_formal, monkeypatch, transport):
    from redis.asyncio import Redis

    p = pending_formal
    _assert_pending_transport(p, transport)
    await producer.test_original_b_producer_kill_retains_decision_pel_and_only_acks_actual_parking(
        p, monkeypatch, "progress_reply")
    b, = [task for task in await p.s.h.tasks.list_session(p.s.session.id)
        if task.operation == "case_approval" and task.status == "recovery_required"]
    caps = replace(dispatch_caps(), controlled_case_settlement_admission_available=True,
        controlled_case_settlement_available=True, controlled_case_repark_admission_available=True,
        controlled_case_repark_writer_available=True,
        controlled_case_approval_settlement_recovery_available=True)
    service = ControlledCaseSettlementRecovery(p.s.h.tasks, controlled_case_reader=ControlledCaseResultReader(
        p.s.h.tasks, approval_continuations=continuations(p), capabilities=caps))
    admission = await service.ensure(wire(p, b.id), capabilities=caps)
    original_root = await p.s.h.tasks.get(p.h.task.id)
    original_messages = (await p.s.h.store.get_session(p.s.session.id)).messages
    original_native = native_originals(p)
    original_requests = len(p.requests)
    effect_key = p.s.h.prefix + ":approval-producer-effects"
    original_effects = await p.s.h.redis.lrange(effect_key, 0, -1)
    assert len(original_effects) == 1

    group = "repark-settlement-" + uuid4().hex
    queue = RedisTaskQueue(p.s.h.settings.database.redis_url,
        stream=p.s.h.settings.orchestration.agent_task_v2_stream, group=group, client=p.s.h.redis)
    await queue.connect()
    await p.s.h.redis.xgroup_setid(queue.stream, group, "$")
    message_id = await queue.enqueue(wire(p, admission.id))
    stream_length = await p.s.h.redis.xlen(queue.stream)
    settings = p.s.h.settings.model_copy(deep=True)
    settings.orchestration.resource_default_lease_seconds = 2
    p.s.h.resources._cleanup_stream = p.s.h.prefix + ":cleanup"
    gate = p.s.h.prefix + ":repark-commit-kill:" + uuid4().hex
    waiting = Redis.from_url(settings.database.redis_url, decode_responses=True, socket_timeout=65)
    context, children = multiprocessing.get_context("spawn"), []
    writer_caps = asdict(caps)

    def start(mode, capability_data):
        child = context.Process(target=dispatch_worker,
            args=(settings.model_dump(mode="json"), p.s.h.prefix, gate + ":" + mode, mode),
            kwargs={"approval_capabilities": capability_data, "queue_group": group})
        children.append(child)
        child.start()
        return child

    try:
        writer = start("before_ack", writer_caps)
        async with asyncio.timeout(50):
            reached = await waiting.blpop(gate + ":before_ack", timeout=10)
            while reached is None and writer.is_alive():
                reached = await waiting.blpop(gate + ":before_ack", timeout=10)
        assert reached is not None and reached[1] == "before_ack", f"Writer exitcode={writer.exitcode}"
        writer.kill()
        await asyncio.to_thread(writer.join, 10)
        assert not writer.is_alive() and writer.exitcode not in {None, 0}

        parked = await p.s.h.tasks.get(admission.id)
        assert parked.status == "completed" and parked.result_status == "waiting_approval"
        receipt = parked.result_payload["case_recovery_settlement_receipt"]
        item = await p.s.d.runs.get_item(p.s.item.id)
        assert item.status == "waiting_approval" and item.result_id is None
        assert item.attempt_no == p.s.attempt.attempt_no
        assert await p.s.h.tasks.get(b.id) == b
        pending, = await queue.pending()
        assert pending["message_id"] == message_id and pending["consumer"] == "isolated-dispatch-before_ack"
        assert pending["times_delivered"] == 1
        assert await p.s.h.redis.xlen(queue.stream) == stream_length
        assert native_originals(p) == original_native
        assert len(p.requests) == original_requests
        assert await p.s.h.redis.lrange(effect_key, 0, -1) == original_effects

        async with asyncio.timeout(8):
            while await p.s.h.resources.list_active():
                await asyncio.sleep(0.1)
        await p.s.h.resources.reap_expired()
        reader_caps = replace(caps, controlled_case_repark_admission_available=False,
            controlled_case_repark_writer_available=False,
            controlled_case_approval_settlement_recovery_available=False)
        reader_caps = asdict(reader_caps)
        await asyncio.sleep(0.35)
        reader = start("read", reader_caps)
        async with asyncio.timeout(50):
            acknowledged = await waiting.blpop(gate + ":read", timeout=10)
            while acknowledged is None and reader.is_alive():
                acknowledged = await waiting.blpop(gate + ":read", timeout=10)
        assert acknowledged is not None and acknowledged[1] == "1", f"Reader exitcode={reader.exitcode}"
        await asyncio.to_thread(reader.join, 10)
        assert not reader.is_alive() and reader.exitcode == 0
        assert await queue.pending() == []
        assert await p.s.h.tasks.get(admission.id) == parked
        assert await p.s.h.tasks.get(b.id) == b
        assert await p.s.h.tasks.get(p.h.task.id) == original_root
        assert await p.s.d.runs.get_item(p.s.item.id) == item
        assert (await p.s.h.store.get_session(p.s.session.id)).messages == original_messages
        assert native_originals(p) == original_native
        assert len([event for event in await p.s.h.store.list_events(p.s.session.id)
            if event.type == "test_run.case_recovery_approval_reparked"
            and event.payload.get("wait_sha256") == receipt["receipt_sha256"]]) == 1
        assert len(p.requests) == original_requests
        assert await p.s.h.redis.lrange(effect_key, 0, -1) == original_effects
        assert await p.s.h.resources.list_active() == []
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
                await asyncio.to_thread(child.join, 10)
                assert not child.is_alive()
        await waiting.aclose()
