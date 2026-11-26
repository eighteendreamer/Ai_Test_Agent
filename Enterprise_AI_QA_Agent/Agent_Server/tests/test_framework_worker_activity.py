"""Durable Worker dispatch boundaries, distinct from external operation stops."""
from __future__ import annotations

import asyncio
import json
import logging
import multiprocessing
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.session import ApprovalDecisionRequest, SessionStatus
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_approval_projection import prepare, projection_harness, projector
from tests.test_framework_model_calls import model_calls_harness, begin, policy
from tests.test_runtime_binding_persistence import make_command


def activity_events(h):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT * FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id'=%s ORDER BY event_sequence",
            (h.session_id, h.task.id))
        return [row for row in cur.fetchall() if row["type"].startswith("agent_task.")]


def test_worker_activity_diagnostics_render_only_approved_scalar_fields():
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    class PrivateValue:
        def __str__(self):
            raise AssertionError('must not format arbitrary activity input')

        __repr__ = __str__

    expected = dict(task_id='task', activity_event_count=2, activity_boundary_index=1,
        activity_event_id='event', activity_event_sequence=42, activity_status='running',
        activity_observed_at='2026-11-04T00:00:00+00:00', activity_execution_returned=False, automatic_replay=False)
    record = logging.makeLogRecord(dict(name='test', levelno=logging.WARNING, msg='controlled_activity_boundary',
        **expected, private_payload=PrivateValue(), activity_boundaries=PrivateValue()))
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert json.loads(rendered.split(' diagnostics=', 1)[1]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("reader", ["task", "root"])
async def test_rejected_clock_order_logs_original_sequence_without_repair(model_calls_harness, caplog, reader):
    h = model_calls_harness
    await h.calls.freeze(h.owner, policy(h))
    await begin(h)
    claimed, running = activity_events(h)
    backwards = claimed['timestamp'] - timedelta(seconds=1)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_event_table} SET timestamp=%s, "
            "payload=jsonb_set(payload,'{framework_worker_activity,event,observed_at}',to_jsonb(%s::text)) WHERE id=%s",
            (backwards, backwards.isoformat(), running['id']))
    before = activity_events(h)
    with pytest.raises(ValueError, match='Worker activity observations are out of order'):
        if reader == "task":
            await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id)
        else:
            await h.calls.root_activity_intervals(h.binding, as_of=claimed['timestamp'] + timedelta(seconds=60))
    rejected, = [r for r in caplog.records if r.message == 'framework_worker_activity_originals_rejected']
    assert (rejected.task_id, rejected.attempt_id, rejected.binding_id) == (h.task.id, h.task.attempt_id, h.binding.binding_id)
    assert rejected.automatic_replay is False and rejected.activity_event_count == 2
    assert rejected.activity_boundaries == [dict(event_id=row['id'], event_sequence=row['event_sequence'],
        status=row['payload']['framework_worker_activity']['event']['status'], observed_at=row['timestamp'].isoformat(),
        execution_returned=row['payload']['framework_worker_activity']['event']['execution_returned']) for row in before]
    assert activity_events(h) == before and rejected.activity_boundaries[1]['observed_at'] < rejected.activity_boundaries[0]['observed_at']
    assert all(set(point) == {'event_id', 'event_sequence', 'status', 'observed_at', 'execution_returned'}
        for point in rejected.activity_boundaries)
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    logged = [r for r in caplog.records if r.message == 'framework_worker_activity_original_boundary']
    assert len(logged) == len(before)
    for index, (record, row) in enumerate(zip(logged, before), 1):
        ContextFilter().filter(record)
        value = json.loads(ContextFormatter(LOG_FORMAT).format(record).split(' diagnostics=', 1)[1])
        assert (value['activity_boundary_index'], value['activity_event_id'], value['activity_event_sequence'],
            value['activity_observed_at']) == (index, row['id'], row['event_sequence'], row['timestamp'].isoformat())
        assert value['task_id'] == h.task.id and value['automatic_replay'] is False


@pytest.mark.asyncio
async def test_root_activity_projection_preserves_original_worker_boundaries(model_calls_harness):
    h = model_calls_harness
    await h.calls.freeze(h.owner, policy(h))
    await begin(h)
    before = activity_events(h)
    running = before[-1]["timestamp"]
    as_of = running + timedelta(seconds=60)
    budget = await h.calls.snapshot(h.binding)
    assert await h.calls.root_activity_intervals(h.binding, as_of=as_of) == [(running, as_of)]
    assert activity_events(h) == before and await h.calls.snapshot(h.binding) == budget
    await h.tasks.finish(h.task, status="completed", result_status="waiting_approval")
    returned = activity_events(h)
    expected = [(running, returned[-1]["timestamp"])]
    assert await h.calls.root_activity_intervals(h.binding) == expected
    assert await h.calls.root_activity_intervals(h.binding, as_of=as_of) == expected
    assert activity_events(h) == returned and await h.calls.snapshot(h.binding) == budget


@pytest.mark.asyncio
async def test_worker_activity_excludes_resource_admission_and_survives_rebuild(model_calls_harness):
    h = model_calls_harness
    await h.tasks.defer(h.task, "fixture resource unavailable")
    await asyncio.sleep(0.04)
    h.tasks = PostgresAgentTaskStore(h.settings, h.store)
    h.task = await h.tasks.claim(h.task.id, worker_id="activity-worker", expected_binding=h.binding)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT clock_timestamp() AS now")
        before = cur.fetchone()["now"]
    await begin(h)
    await h.tasks.finish(h.task, status="completed", result_status="waiting_approval")
    events = activity_events(h)
    has_facts = all("framework_worker_activity" in event["payload"] for event in events)
    assert has_facts
    journals = await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id)
    first, second = journals.values()
    assert first.origin_observed and second.origin_observed
    assert [event.status for event in first.events] == ["claimed", "waiting_resource"]
    assert first.activity_intervals() == []
    assert [event.status for event in second.events] == ["claimed", "running", "completed"]
    assert second.events[-1].execution_returned
    assert second.events[-1].result_status == "waiting_approval"
    assert second.activity_intervals() == [(second.events[1].observed_at, second.events[2].observed_at)]
    assert second.events[1].observed_at >= before
    assert second.events[0].observed_at - first.events[-1].observed_at >= timedelta(seconds=0.04)
    assert [event["timestamp"] for event in events] == [
        point.observed_at for journal in journals.values() for point in journal.events]


@pytest.mark.asyncio
async def test_root_activity_continues_across_approval_resume_worker(projection_harness):
    """A later approval Worker contributes activity under the same binding only."""
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

    h = projection_harness
    calls = PostgresFrameworkModelCalls(h.settings)
    await calls.initialize()
    await calls.freeze(h.owner.runtime_owner, policy(h))
    proposal = prepare(h)
    await projector(h).project(h.owner.runtime_owner, proposal)
    origin_task_id = h.owner.id
    origin_attempt_id = h.owner.attempt_id

    session = await h.store.get_session(h.session_id)

    def park(metadata, _status):
        metadata["pending_turn"] = {
            "turn_id": h.binding.turn_id,
            "pending_approval_ids": [proposal.approval.id],
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")},
        }
        metadata["control"] = {"control_state": "waiting_approval"}

    assert await h.store.update_status_and_mutate_metadata(
        h.session_id,
        status=SessionStatus.waiting_approval,
        mutate=park,
        turn_lease_token=h.owner.lease_token,
    )
    await h.tasks.finish(h.owner, status="completed", result_status="waiting_approval")

    command = make_command(h, h.binding).model_copy(update={
        "operation": "approval_resume",
        "reference_id": proposal.approval.id,
        "project_id": session.project_id,
    })
    submitted = await h.tasks.submit_approval_v2(
        command,
        proposal.approval.id,
        ApprovalDecisionRequest(decision="approved", reason="activity continuity fixture"),
    )
    resumed = await h.tasks.claim(
        submitted.id,
        worker_id="approval-activity-worker",
        expected_binding=h.binding,
    )
    assert resumed.id != origin_task_id and resumed.runtime_binding == h.binding
    assert resumed.attempt_id != origin_attempt_id
    await h.tasks.begin(resumed, resource_id="root-activity-resume", fencing_token=2)
    await h.tasks.finish(resumed, status="completed", result_status="completed")

    base = datetime(2026, 11, 26, tzinfo=timezone.utc)
    timeline = {
        (origin_task_id, "claimed"): base,
        (origin_task_id, "running"): base + timedelta(seconds=10),
        (origin_task_id, "completed"): base + timedelta(seconds=20),
        (resumed.id, "claimed"): base + timedelta(seconds=60),
        (resumed.id, "running"): base + timedelta(seconds=70),
        (resumed.id, "completed"): base + timedelta(seconds=80),
    }
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT id, payload->>'task_id' AS task_id, "
            f"payload->'framework_worker_activity'->'event'->>'status' AS activity_status "
            f"FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id' IN (%s,%s) "
            "AND payload ? %s ORDER BY event_sequence",
            (h.session_id, origin_task_id, resumed.id, "framework_worker_activity"),
        )
        rows = cur.fetchall()
        assert len(rows) == len(timeline)
        for row in rows:
            observed_at = timeline[(row["task_id"], row["activity_status"])]
            cur.execute(
                f"UPDATE {h.settings.database.postgres_event_table} "
                "SET timestamp=%s, payload=jsonb_set(payload, "
                "'{framework_worker_activity,event,observed_at}', to_jsonb(%s::text)) "
                "WHERE id=%s",
                (observed_at, observed_at.isoformat(), row["id"]),
            )

    intervals = await calls.root_activity_intervals(
        h.binding,
        as_of=base + timedelta(seconds=90),
    )
    assert intervals == [
        (base + timedelta(seconds=10), base + timedelta(seconds=20)),
        (base + timedelta(seconds=70), base + timedelta(seconds=80)),
    ]
    assert sum((end - start).total_seconds() for start, end in intervals) == 20


@pytest.mark.asyncio
async def test_revoked_worker_authority_does_not_prove_dispatch_return(model_calls_harness):
    h = model_calls_harness
    await begin(h)
    assert await h.tasks.interrupt(h.session_id)
    has_facts = all("framework_worker_activity" in event["payload"] for event in activity_events(h))
    assert has_facts
    journal = (await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id))[h.task.attempt_id]
    assert [event.status for event in journal.events] == ["claimed", "running", "interrupted"]
    assert not journal.events[-1].execution_returned
    with pytest.raises(ValueError, match="explicit as_of"):
        journal.activity_intervals()
    end = journal.events[-1].observed_at + timedelta(seconds=10)
    assert journal.activity_intervals(as_of=end) == [(journal.events[1].observed_at, end)]


@pytest.mark.asyncio
async def test_expired_claim_has_no_execution_and_does_not_lose_its_final_boundary(model_calls_harness):
    h = model_calls_harness
    first_id = h.task.attempt_id
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_session_table} SET metadata=jsonb_set(metadata,"
            "'{turn_lease_expires_at}',to_jsonb(clock_timestamp()-interval '1 second')) WHERE id=%s", (h.session_id,))
    h.task = await h.tasks.claim(h.task.id, worker_id="replacement", expected_binding=h.binding)
    assert h.task.attempt_id != first_id
    first, second = (await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id)).values()
    assert [event.status for event in first.events] == ["claimed", "interrupted"]
    assert first.activity_intervals() == []
    assert [event.status for event in second.events] == ["claimed"]
    assert second.activity_intervals() == []


@pytest.mark.asyncio
async def test_failed_transition_and_heartbeat_do_not_append_activity(model_calls_harness):
    h = model_calls_harness
    results = await asyncio.gather(begin(h), begin(h), return_exceptions=True)
    assert sum(result is None for result in results) == 1
    assert sum(isinstance(result, ValueError) for result in results) == 1
    before = await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id)
    assert await h.tasks.renew_framework_execution(h.task, 60)
    assert await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id) == before
    await h.tasks.finish(h.task, status="failed", error_code="controlled_dispatch_error")
    after = await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id)
    with pytest.raises(ContinuationLeaseLostError):
        await h.tasks.finish(h.task, status="failed", error_code="duplicate")
    assert await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id) == after
    journal = after[h.task.attempt_id]
    assert [point.status for point in journal.events] == ["claimed", "running", "failed"]
    assert journal.events[-1].execution_returned
    assert journal.activity_intervals() == [(journal.events[1].observed_at, journal.events[2].observed_at)]


@pytest.mark.asyncio
async def test_activity_event_io_failure_rolls_back_task_and_attempt(model_calls_harness, monkeypatch):
    h = model_calls_harness
    before = await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id)
    append = h.store.append_event_in_transaction

    def fail(cur, session_id, event, **kwargs):
        if event.type == "agent_task.running":
            raise ConnectionError("controlled activity event I/O failure")
        return append(cur, session_id, event, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(h.store, "append_event_in_transaction", fail)
        with pytest.raises(ConnectionError, match="activity event I/O"):
            await begin(h)
    assert (await h.tasks.get(h.task.id)).status == "claimed"
    assert await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id) == before
    await begin(h)
    assert len(activity_events(h)) == 2


@pytest.mark.asyncio
async def test_missing_old_history_is_not_backfilled_from_attempt_timestamps(model_calls_harness):
    h = model_calls_harness
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_event_table} SET payload=payload-'framework_worker_activity' "
            "WHERE session_id=%s", (h.session_id,))
    assert (await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id))[h.task.attempt_id] is None
    await begin(h)
    journal = (await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id))[h.task.attempt_id]
    assert not journal.origin_observed
    assert [point.status for point in journal.events] == ["running"]
    with pytest.raises(ValueError, match="explicit as_of"):
        journal.activity_intervals()
    with pytest.raises(KeyError):
        await h.tasks.get_framework_worker_activity(h.task.id, session_id=str(uuid4()))


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["binding_id", "attempt_id", "worker_id", "observed_at", "schema_version",
    "scope", "status", "execution_returned", "attempt_state", "task_state"])
async def test_activity_drift_is_visible_and_does_not_block_legal_task_execution(model_calls_harness, caplog, changed):
    h = model_calls_harness
    caplog.set_level(logging.WARNING)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        if changed in {"attempt_state", "task_state"}:
            table = h.settings.database.postgres_agent_attempt_table if changed == "attempt_state" else h.settings.database.postgres_agent_task_table
            identity = h.task.attempt_id if changed == "attempt_state" else h.task.id
            cur.execute(f"UPDATE {table} SET status='failed' WHERE id=%s", (identity,))
        else:
            path = ["framework_worker_activity", "event", changed] if changed in {"observed_at", "status", "execution_returned"} else ["framework_worker_activity", changed]
            value = {"schema_version": 99, "status": "running", "execution_returned": True,
                "observed_at": "2000-01-01T00:00:00"}.get(changed, "foreign")
            cur.execute(f"UPDATE {h.settings.database.postgres_event_table} SET payload=jsonb_set(payload,%s,%s::jsonb) "
                "WHERE session_id=%s AND type='agent_task.claimed'", (path, json.dumps(value), h.session_id))
    with pytest.raises(ValueError):
        await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id)
    assert any(record.message == "framework_worker_activity_read_rejected" for record in caplog.records)
    if changed not in {"attempt_state", "task_state"}:
        # Diagnostic corruption is not an execution gate; retain the raw event.
        before = activity_events(h)[0]
        await begin(h)
        assert activity_events(h)[0] == before


@pytest.mark.parametrize("changed", ["naive", "reverse", "false_return", "after_return"])
def test_worker_activity_schema_rejects_contradictory_boundaries(changed):
    from src.schemas.framework_worker_activity import FrameworkWorkerActivity

    now = datetime.now(timezone.utc)
    events = [dict(status="claimed", execution_returned=False, observed_at=now),
        dict(status="running", execution_returned=False, observed_at=now + timedelta(seconds=1))]
    if changed == "naive":
        events[0]["observed_at"] = now.replace(tzinfo=None)
    elif changed == "reverse":
        events[1]["observed_at"] = now - timedelta(seconds=1)
    elif changed == "false_return":
        events[0]["execution_returned"] = True
    else:
        events[0].update(status="completed", execution_returned=True)
    with pytest.raises(ValueError):
        FrameworkWorkerActivity(binding_id="binding", session_id="session", turn_id="turn", task_id="task",
            attempt_id="attempt", worker_id="worker", events=events)


@pytest.mark.parametrize("events", [
    [
        {"status": "claimed", "execution_returned": False, "observed_at": datetime(2026, 10, 30, tzinfo=timezone.utc)},
        {"status": "waiting_resource", "execution_returned": False,
            "observed_at": datetime(2026, 10, 30, 0, 0, 1, tzinfo=timezone.utc)},
        {"status": "running", "execution_returned": False,
            "observed_at": datetime(2026, 10, 30, 0, 0, 2, tzinfo=timezone.utc)},
    ],
    [
        {"status": "claimed", "execution_returned": False, "observed_at": datetime(2026, 10, 30, tzinfo=timezone.utc)},
        {"status": "running", "execution_returned": False,
            "observed_at": datetime(2026, 10, 30, 0, 0, 1, tzinfo=timezone.utc)},
        {"status": "recovery_required", "execution_returned": False,
            "observed_at": datetime(2026, 10, 30, 0, 0, 2, tzinfo=timezone.utc)},
        {"status": "running", "execution_returned": False,
            "observed_at": datetime(2026, 10, 30, 0, 0, 3, tzinfo=timezone.utc)},
    ],
])
def test_worker_activity_rejects_events_after_attempt_is_settled(events):
    from src.schemas.framework_worker_activity import FrameworkWorkerActivity

    with pytest.raises(ValueError, match="invalid Worker attempt transition"):
        FrameworkWorkerActivity(binding_id="binding", session_id="session", turn_id="turn", task_id="task",
            attempt_id="attempt", worker_id="worker", events=events)


@pytest.mark.parametrize("events", [
    [
        {"status": "claimed", "execution_returned": False, "observed_at": datetime(2026, 10, 30, tzinfo=timezone.utc)},
        {"status": "running", "execution_returned": False,
            "observed_at": datetime(2026, 10, 30, 0, 0, 1, tzinfo=timezone.utc)},
        {"status": "waiting_resource", "execution_returned": False,
            "observed_at": datetime(2026, 10, 30, 0, 0, 2, tzinfo=timezone.utc)},
    ],
    [
        {"status": "claimed", "execution_returned": False, "observed_at": datetime(2026, 10, 30, tzinfo=timezone.utc)},
        {"status": "running", "execution_returned": False,
            "observed_at": datetime(2026, 10, 30, 0, 0, 1, tzinfo=timezone.utc)},
        {"status": "running", "execution_returned": False,
            "observed_at": datetime(2026, 10, 30, 0, 0, 2, tzinfo=timezone.utc)},
    ],
])
def test_worker_activity_rejects_transitions_not_written_by_task_store(events):
    from src.schemas.framework_worker_activity import FrameworkWorkerActivity

    with pytest.raises(ValueError, match="invalid Worker attempt transition"):
        FrameworkWorkerActivity(binding_id="binding", session_id="session", turn_id="turn", task_id="task",
            attempt_id="attempt", worker_id="worker", events=events)


def worker_paused_in_dispatch(settings_data, binding_data, prefix):
    """Actual Redis Worker/dispatcher/Session; Runtime is a controlled gate."""
    from redis.asyncio import Redis
    from src.core.config import Settings
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.redis_task_worker import RedisTaskWorker
    from src.runtime.resource_lease_manager import RedisResourceLeaseManager
    from src.schemas.runtime_binding import RuntimeBinding
    from tests.test_agent_task_dispatch import Runtime, build_services

    async def run():
        settings = Settings.model_validate(settings_data)
        binding = RuntimeBinding.model_validate(binding_data)
        redis = Redis.from_url(settings.database.redis_url, decode_responses=True)
        resources = RedisResourceLeaseManager(settings.database.redis_url, key_prefix=prefix, client=redis)
        await resources.connect()
        runtime = Runtime()
        async def blocked_runtime(*args, **kwargs):
            await redis.incr(prefix + ":activity:calls")
            await redis.rpush(prefix + ":activity:entered", "runtime_entered")
            await asyncio.Event().wait()
        runtime.execute_turn = blocked_runtime
        _, _, _, dispatcher = build_services(settings, runtime, resources)
        dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(binding.dependency_lock_sha256, True))
        queue = RedisTaskQueue(settings.database.redis_url, stream=settings.orchestration.agent_task_v2_stream,
            group="activity-worker", client=redis)
        await queue.connect()
        worker = RedisTaskWorker(queue, consumer="activity-worker", block_ms=100,
            handler=lambda delivery: dispatcher.handle_v2(delivery, worker_id="activity-worker"))
        await worker.run_once()

    asyncio.run(run())


@pytest.mark.asyncio
async def test_independent_worker_kill_preserves_open_tail_after_owner_expiry(model_calls_harness):
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from tests.test_framework_task_control import wait_gate

    h = model_calls_harness
    await h.calls.freeze(h.owner, policy(h))
    await h.tasks.defer(h.task, "hand off to independent Worker")
    h.settings.orchestration.turn_execution_lease_seconds = 120
    queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
        group="activity-worker", client=h.redis)
    await queue.connect()
    assert await h.outbox.relay_once(queue_for_stream=lambda stream: queue if stream == queue.stream else None) == 1
    process = multiprocessing.get_context("spawn").Process(target=worker_paused_in_dispatch,
        args=(h.settings.model_dump(mode="json"), h.binding.model_dump(mode="json"), h.prefix))
    process.start()
    try:
        reached = await wait_gate(h.redis, h.prefix + ":activity:entered", 60, process=process)
        assert reached[1] == "runtime_entered"
        running = await h.tasks.get(h.task.id)
        assert running.status == "running" and running.worker_id == "activity-worker"
        before = await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id)
        process.terminate()
        await asyncio.to_thread(process.join, 15)
        assert not process.is_alive() and process.exitcode != 0
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.settings.database.postgres_session_table} SET metadata=jsonb_set(metadata,"
                "'{turn_lease_expires_at}',to_jsonb(clock_timestamp()-interval '1 second')) WHERE id=%s", (h.session_id,))
        recovered = await h.tasks.claim(h.task.id, worker_id="replacement", expected_binding=h.binding)
        assert recovered.status == "recovery_required" and recovered.attempt_id == running.attempt_id
        restarted = PostgresAgentTaskStore(h.settings, h.store)
        journals = await restarted.get_framework_worker_activity(h.task.id, session_id=h.session_id)
        journal = journals[running.attempt_id]
        assert journal.events[:-1] == before[running.attempt_id].events
        assert [point.status for point in journal.events] == ["claimed", "running", "recovery_required"]
        assert not journal.events[-1].execution_returned
        end = journal.events[-1].observed_at + timedelta(seconds=30)
        assert journal.activity_intervals(as_of=end) == [(journal.events[1].observed_at, end)]
        with pytest.raises(ValueError, match="explicit as_of"):
            journal.activity_intervals()
        reader = PostgresFrameworkModelCalls(h.settings)
        with pytest.raises(ValueError, match="explicit as_of"):
            await reader.root_activity_intervals(h.binding)
        assert await reader.root_activity_intervals(h.binding, as_of=end) == [
            (journal.events[1].observed_at, end)
        ]
        assert await h.redis.get(h.prefix + ":activity:calls") == "1"
    finally:
        if process.is_alive():
            process.terminate()
        await asyncio.to_thread(process.join, 15)


@pytest.mark.asyncio
async def test_root_activity_excludes_api_subagent_wait_inside_running_worker(model_calls_harness):
    """An API subagent poll is a durable wait even while its parent Worker stays running."""
    from types import SimpleNamespace

    from src.application.orchestration.coordinator_runtime_service import CoordinatorRuntimeService
    from src.core.config import Settings
    from src.modes.api_testing_mode.campaign_state import ExecutionPolicy
    from src.modes.api_testing_mode.credential_manager import CredentialManager
    from src.modes.api_testing_mode.subagent_coordinator import ApiSubagentCoordinator
    from src.modes.api_testing_mode.task_pool import ApiTaskPool
    from src.registry.agents import AgentRegistry
    from src.runtime.execution_context import framework_owner_scope
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

    h = model_calls_harness
    await h.calls.freeze(h.owner, policy(h))
    await begin(h)

    class ChildSessions:
        def __init__(self):
            self.reads = 0

        async def get_session(self, _session_id):
            self.reads += 1
            status = SessionStatus.running if self.reads == 1 else SessionStatus.completed
            return SimpleNamespace(status=status)

    coordinator_runtime = CoordinatorRuntimeService(
        settings=Settings.model_validate(h.settings.model_dump(mode="json")),
        store=h.store,
        session_service=None,
        agent_registry=AgentRegistry(),
    )
    coordinator_runtime.set_agent_task_store(h.tasks)
    sessions = ChildSessions()
    coordinator = ApiSubagentCoordinator(
        pool=ApiTaskPool([]),
        policy=ExecutionPolicy(),
        coordinator_runtime_service=coordinator_runtime,
        session_store=sessions,
        parent_context={"session_id": h.session_id, "turn_id": h.binding.turn_id},
        credential_manager=CredentialManager(),
        poll_interval_seconds=0.1,
    )
    stale_owner = h.owner.model_copy(update={"owner_epoch": h.owner.owner_epoch + 1})
    with framework_owner_scope(stale_owner), pytest.raises(ContinuationLeaseLostError):
        await coordinator._wait_for_sessions(["child-session"], timeout_seconds=1)
    assert sessions.reads == 0
    with framework_owner_scope(h.owner):
        settled, timed_out = await coordinator._wait_for_sessions(["child-session"], timeout_seconds=1)
    assert sessions.reads == 2 and [item.status for item in settled] == [SessionStatus.completed]
    assert timed_out == set()
    await h.tasks.finish(h.task, status="completed", result_status="completed")

    wait_key = "framework_worker_activity_wait"
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT id, type, timestamp, payload FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id'=%s AND payload ? %s ORDER BY event_sequence",
            (h.session_id, h.task.id, wait_key),
        )
        wait_rows = cur.fetchall()
    assert len(wait_rows) == 2, (
        "the production API child-session wait must persist its start and completion boundaries; "
        f"found {len(wait_rows)}"
    )
    assert [row["type"] for row in wait_rows] == [
        "agent_task.activity_wait_started", "agent_task.activity_wait_finished",
    ]
    assert [row["payload"][wait_key]["event"]["transition"] for row in wait_rows] == ["started", "finished"]
    assert [row["payload"][wait_key]["event"]["owner_epoch"] for row in wait_rows] == [
        h.owner.owner_epoch, h.owner.owner_epoch,
    ]

    base = datetime(2026, 11, 26, tzinfo=timezone.utc)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT id, payload->'framework_worker_activity'->'event'->>'status' AS status "
            f"FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id'=%s AND payload ? %s ORDER BY event_sequence",
            (h.session_id, h.task.id, "framework_worker_activity"),
        )
        worker_rows = cur.fetchall()
        assert [row["status"] for row in worker_rows] == ["claimed", "running", "completed"]
        worker_times = {"claimed": base, "running": base + timedelta(seconds=10),
            "completed": base + timedelta(seconds=110)}
        for row in worker_rows:
            observed_at = worker_times[row["status"]]
            cur.execute(
                f"UPDATE {h.settings.database.postgres_event_table} SET timestamp=%s, "
                "payload=jsonb_set(payload,'{framework_worker_activity,event,observed_at}',to_jsonb(%s::text)) "
                "WHERE id=%s",
                (observed_at, observed_at.isoformat(), row["id"]),
            )
        for row, offset in zip(wait_rows, (20, 100), strict=True):
            observed_at = base + timedelta(seconds=offset)
            cur.execute(
                f"UPDATE {h.settings.database.postgres_event_table} SET timestamp=%s, "
                "payload=jsonb_set(payload,'{framework_worker_activity_wait,event,observed_at}',to_jsonb(%s::text)) "
                "WHERE id=%s",
                (observed_at, observed_at.isoformat(), row["id"]),
            )

    as_of = base + timedelta(seconds=120)
    journal = (await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id))[h.task.attempt_id]
    expected = [
        (base + timedelta(seconds=10), base + timedelta(seconds=20)),
        (base + timedelta(seconds=100), base + timedelta(seconds=110)),
    ]
    assert journal.activity_intervals() == expected
    assert await PostgresFrameworkModelCalls(h.settings).root_activity_intervals(h.binding, as_of=as_of) == expected


@pytest.mark.asyncio
async def test_root_activity_excludes_security_subagent_wait_inside_running_worker(model_calls_harness):
    """The security campaign child poll is also a wait inside its active parent Worker."""
    from types import SimpleNamespace

    from src.application.orchestration.coordinator_runtime_service import CoordinatorRuntimeService
    from src.core.config import Settings
    from src.modes.security_testing_mode.subagent_coordinator import SecuritySubagentCoordinator
    from src.modes.security_testing_mode.task_pool import SecurityTaskPool
    from src.registry.agents import AgentRegistry
    from src.runtime.execution_context import framework_owner_scope

    h = model_calls_harness
    await h.calls.freeze(h.owner, policy(h))
    await begin(h)

    class ChildSessions:
        def __init__(self):
            self.reads = 0

        async def get_session(self, _session_id):
            self.reads += 1
            status = SessionStatus.running if self.reads == 1 else SessionStatus.completed
            return SimpleNamespace(status=status, id="child-session")

    coordinator_runtime = CoordinatorRuntimeService(
        settings=Settings.model_validate(h.settings.model_dump(mode="json")),
        store=h.store,
        session_service=None,
        agent_registry=AgentRegistry(),
    )
    coordinator_runtime.set_agent_task_store(h.tasks)
    sessions = ChildSessions()
    coordinator = SecuritySubagentCoordinator(
        pool=SecurityTaskPool([]),
        coordinator_runtime_service=coordinator_runtime,
        session_store=sessions,
        parent_context={"session_id": h.session_id, "turn_id": h.binding.turn_id},
        poll_interval_seconds=0.1,
    )
    with framework_owner_scope(h.owner):
        settled = await coordinator._wait_for_sessions(["child-session"], overall_timeout_seconds=1)
    assert sessions.reads == 2 and [item.status for item in settled] == [SessionStatus.completed]
    await h.tasks.finish(h.task, status="completed", result_status="completed")

    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT id, type, payload FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id'=%s AND payload ? %s ORDER BY event_sequence",
            (h.session_id, h.task.id, "framework_worker_activity_wait"),
        )
        wait_rows = cur.fetchall()
    assert len(wait_rows) == 2, (
        "the production security child-session wait must persist its start and completion boundaries; "
        f"found {len(wait_rows)}"
    )
    assert [row["payload"]["framework_worker_activity_wait"]["event"]["transition"]
        for row in wait_rows] == ["started", "finished"]
    base = datetime(2026, 11, 26, tzinfo=timezone.utc)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT id, payload->'framework_worker_activity'->'event'->>'status' AS status "
            f"FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id'=%s AND payload ? %s ORDER BY event_sequence",
            (h.session_id, h.task.id, "framework_worker_activity"),
        )
        worker_rows = cur.fetchall()
        worker_times = {"claimed": base, "running": base + timedelta(seconds=10),
            "completed": base + timedelta(seconds=110)}
        for row in worker_rows:
            observed_at = worker_times[row["status"]]
            cur.execute(
                f"UPDATE {h.settings.database.postgres_event_table} SET timestamp=%s, "
                "payload=jsonb_set(payload,'{framework_worker_activity,event,observed_at}',to_jsonb(%s::text)) "
                "WHERE id=%s",
                (observed_at, observed_at.isoformat(), row["id"]),
            )
        for row, offset in zip(wait_rows, (20, 100), strict=True):
            observed_at = base + timedelta(seconds=offset)
            cur.execute(
                f"UPDATE {h.settings.database.postgres_event_table} SET timestamp=%s, "
                "payload=jsonb_set(payload,'{framework_worker_activity_wait,event,observed_at}',to_jsonb(%s::text)) "
                "WHERE id=%s",
                (observed_at, observed_at.isoformat(), row["id"]),
            )
    as_of = base + timedelta(seconds=120)
    expected = [
        (base + timedelta(seconds=10), base + timedelta(seconds=20)),
        (base + timedelta(seconds=100), base + timedelta(seconds=110)),
    ]
    journal = (await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id))[h.task.attempt_id]
    assert journal.activity_intervals() == expected
    assert await h.calls.root_activity_intervals(h.binding, as_of=as_of) == expected
    await coordinator._wait_for_sessions(["child-session"], overall_timeout_seconds=1)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT COUNT(*) AS count FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id'=%s AND payload ? %s",
            (h.session_id, h.task.id, "framework_worker_activity_wait"),
        )
        assert cur.fetchone()["count"] == 2


@pytest.mark.asyncio
async def test_root_activity_excludes_security_runtime_specialist_wait_inside_running_worker(model_calls_harness):
    """Security's direct analysis specialist wait must share the Worker activity journal."""
    from types import SimpleNamespace

    from src.application.orchestration.coordinator_runtime_service import CoordinatorRuntimeService
    from src.core.config import Settings
    from src.modes.security_testing_mode.runtime import SecurityTestingModeRuntime
    from src.registry.agents import AgentRegistry
    from src.runtime.execution_context import framework_owner_scope

    h = model_calls_harness
    await h.calls.freeze(h.owner, policy(h))
    await begin(h)

    class ChildSessions:
        def __init__(self):
            self.reads = 0

        async def get_session(self, _session_id):
            self.reads += 1
            status = SessionStatus.running if self.reads == 1 else SessionStatus.completed
            return SimpleNamespace(status=status, id="child-session")

    coordinator_runtime = CoordinatorRuntimeService(
        settings=Settings.model_validate(h.settings.model_dump(mode="json")),
        store=h.store,
        session_service=None,
        agent_registry=AgentRegistry(),
    )
    coordinator_runtime.set_agent_task_store(h.tasks)
    sessions = ChildSessions()
    runtime = SecurityTestingModeRuntime(
        coordinator_runtime_service=coordinator_runtime,
        session_store=sessions,
    )
    with framework_owner_scope(h.owner):
        settled = await runtime._wait_for_worker_sessions(["child-session"], overall_timeout_seconds=1)
    assert sessions.reads == 2 and [item.status for item in settled] == [SessionStatus.completed]
    await h.tasks.finish(h.task, status="completed", result_status="completed")

    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT payload FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id'=%s AND payload ? %s ORDER BY event_sequence",
            (h.session_id, h.task.id, "framework_worker_activity_wait"),
        )
        wait_rows = cur.fetchall()
    assert len(wait_rows) == 2, (
        "the security runtime specialist wait must persist its start and completion boundaries; "
        f"found {len(wait_rows)}"
    )
    assert [row["payload"]["framework_worker_activity_wait"]["event"]["transition"]
        for row in wait_rows] == ["started", "finished"]
    await runtime._wait_for_worker_sessions(["child-session"], overall_timeout_seconds=1)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT COUNT(*) AS count FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id'=%s AND payload ? %s",
            (h.session_id, h.task.id, "framework_worker_activity_wait"),
        )
        assert cur.fetchone()["count"] == 2


def test_worker_activity_subtracts_only_complete_nested_waits():
    from src.schemas.framework_worker_activity import (
        FrameworkWorkerActivity, WorkerActivityEvent, WorkerActivityWaitEvent,
    )

    start = datetime(2026, 11, 26, tzinfo=timezone.utc)
    events = [
        WorkerActivityEvent(status="claimed", execution_returned=False, observed_at=start),
        WorkerActivityEvent(status="running", execution_returned=False,
            observed_at=start + timedelta(seconds=10)),
        WorkerActivityEvent(status="completed", execution_returned=True,
            observed_at=start + timedelta(seconds=110)),
    ]
    wait_started = WorkerActivityWaitEvent(wait_id="wait-1", transition="started", owner_epoch=1,
        observed_at=start + timedelta(seconds=20))
    wait_finished = WorkerActivityWaitEvent(wait_id="wait-1", transition="finished", owner_epoch=1,
        observed_at=start + timedelta(seconds=100))
    identity = dict(binding_id="binding", session_id="session", turn_id="turn", task_id="task",
        attempt_id="attempt", worker_id="worker", events=events)
    complete = FrameworkWorkerActivity(**identity, waits=[wait_started, wait_finished])
    open_wait = FrameworkWorkerActivity(**identity, waits=[wait_started])

    assert complete.activity_intervals() == [
        (start + timedelta(seconds=10), start + timedelta(seconds=20)),
        (start + timedelta(seconds=100), start + timedelta(seconds=110)),
    ]
    assert open_wait.activity_intervals() == [
        (start + timedelta(seconds=10), start + timedelta(seconds=110)),
    ]
    open_worker_tail = FrameworkWorkerActivity(**{
        **identity, "events": events[:2],
    }, waits=[wait_started])
    assert open_worker_tail.activity_intervals(as_of=start + timedelta(seconds=120)) == [
        (start + timedelta(seconds=10), start + timedelta(seconds=120)),
    ]
    outside_wait = [
        wait_started.model_copy(update={"observed_at": start + timedelta(seconds=5)}),
        wait_finished.model_copy(update={"observed_at": start + timedelta(seconds=6)}),
    ]
    with pytest.raises(ValueError, match="no containing active interval"):
        FrameworkWorkerActivity(**identity, waits=outside_wait).activity_intervals()


@pytest.mark.asyncio
async def test_root_activity_excludes_duplicate_dispatch_receipt_wait(model_calls_harness):
    """A duplicate dispatch waits on its winning caller's receipt, not on execution."""
    from types import SimpleNamespace

    from src.application.orchestration.coordinator_runtime_service import (
        CoordinatorRuntimeService,
        WorkerDispatchSpec,
    )
    from src.core.config import Settings
    from src.registry.agents import AgentRegistry
    from src.runtime.execution_context import framework_owner_scope
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

    h = model_calls_harness
    await h.calls.freeze(h.owner, policy(h))
    await begin(h)

    class DispatchReceiptStore:
        def __init__(self):
            self.reads = 0

        async def get_session(self, _session_id):
            self.reads += 1
            claims = [{
                "turn_id": h.binding.turn_id,
                "dispatch_key": "duplicate-task",
                "request_fingerprint": "request-fingerprint",
            }]
            records = [] if self.reads == 1 else [{
                "task_id": "duplicate-task",
                "parent_turn_id": h.binding.turn_id,
                "status": "running",
                "child_session_id": "child-session",
            }]
            return SimpleNamespace(metadata={
                "coordinator_dispatch_claims": claims,
                "worker_dispatches": records,
            })

    coordinator = CoordinatorRuntimeService(
        settings=Settings.model_validate(h.settings.model_dump(mode="json")),
        store=DispatchReceiptStore(),
        session_service=None,
        agent_registry=AgentRegistry(),
    )
    coordinator.set_agent_task_store(h.tasks)
    spec = WorkerDispatchSpec(
        task_id="duplicate-task",
        description="Duplicate dispatch receipt race",
        prompt="Return the persisted receipt",
        agent_key="qa-planner",
    )
    with framework_owner_scope(h.owner):
        result = await coordinator._duplicate_dispatch_receipt(
            h.session_id,
            h.binding.turn_id,
            "root-trace",
            "duplicate-task",
            "request-fingerprint",
            [spec],
        )

    assert result["status"] == "duplicate"
    assert coordinator._store.reads == 2
    await h.tasks.finish(h.task, status="completed", result_status="completed")

    wait_key = "framework_worker_activity_wait"
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT payload FROM {h.settings.database.postgres_event_table} "
            "WHERE session_id=%s AND payload->>'task_id'=%s AND payload ? %s ORDER BY event_sequence",
            (h.session_id, h.task.id, wait_key),
        )
        wait_rows = cur.fetchall()
    assert len(wait_rows) == 2, (
        "the duplicate dispatch receipt wait must persist start and completion boundaries; "
        f"found {len(wait_rows)}"
    )
    assert [row["payload"][wait_key]["event"]["transition"] for row in wait_rows] == [
        "started", "finished",
    ]

    journal = (await h.tasks.get_framework_worker_activity(h.task.id, session_id=h.session_id))[
        h.task.attempt_id
    ]
    assert len(journal.activity_intervals()) == 2
    assert await PostgresFrameworkModelCalls(h.settings).root_activity_intervals(h.binding) == (
        journal.activity_intervals()
    )
