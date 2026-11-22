"""Recovery contract for a real killed B with retained, unparked progress."""
from dataclasses import replace
import json
from uuid import uuid4

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.controlled_case_settlement_recovery import ControlledCaseSettlementRecovery
from src.runtime.redis_task_worker import RedisTaskWorker
from src.schemas.framework_approval import approval_value_hash
from tests import test_controlled_case_approval_producer_process as producer
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_dispatch import dispatch_caps
from tests.test_controlled_case_approval_claim import wire, implementation as continuations
from tests.test_controlled_case_approval_progress import implementation as progress
from tests.test_controlled_case_approval_wait import facts


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{}, {"single_tool": True}], indirect=True)
async def test_killed_b_with_retained_progress_admits_only_repark_recovery(pending_formal, monkeypatch, caplog):
    p = pending_formal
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
