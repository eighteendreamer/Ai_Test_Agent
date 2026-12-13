from __future__ import annotations

import asyncio
import json
import multiprocessing
import socket
from datetime import UTC, datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import uvicorn
from fastapi import FastAPI
from redis.asyncio import Redis

from src.api.routes.sessions import router
from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.application.orchestration.input_orchestrator_service import (
    InputOrchestratorService,
)
from src.application.runtime.runtime_service import RuntimeService, RuntimeTurnResult
from src.application.sessions.session_service import SessionService
from src.core.config import get_settings
from src.core.request_context import bind_request_context
from src.domain.models import SessionRecord
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask, RedisTaskQueue
from src.registry.modes import ModeRegistry
from src.runtime.execution_context import graph_event_scope
from src.runtime.execution_logging import append_graph_event
from src.runtime.postgres_agent_task_store import AgentSubmissionConflict, PostgresAgentTaskStore
from src.runtime.postgres_session_store import PostgresSessionStore
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.redis_task_worker import RedisTaskWorker
from src.runtime.resource_lease_manager import RedisResourceLeaseManager, ResourceLeaseRenewal
from src.runtime.task_deferred import TaskDeferred
from src.schemas.agent_task import AgentTaskRecord
from src.schemas.session import (
    ApprovalDecisionRequest,
    HeadlessExecutionRequest,
    InterruptSessionRequest,
    PauseSessionRequest,
    PendingInputQueueEntry,
    ResumeSessionRequest,
    RuntimeMode,
    SendMessageRequest,
    SessionMode,
    SessionSnapshot,
    SessionStatus,
    ToolApprovalRequest,
    ToolApprovalStatus,
)
from tests.live_postgres_config import LivePostgresTestConfig
from tests.framework_worker_diagnostics import agent_worker_process as worker_process
from tests.test_live_postgres_concurrency import _drop_tables


class Runtime:
    def __init__(self):
        self.calls = []
        self.messages = []
        self.entered = asyncio.Event()
        self.finish = None
        self.interrupted = False
        self.paused = False
        self.pause_probe = None
        self.resume_calls = []
        self.approval_calls = []

    def request_interrupt(self, *args):
        self.interrupted = True
        if self.finish is not None:
            self.finish.set()

    def register_pause_probe(self, session_id, probe):
        self.pause_probe = probe

    def unregister_pause_probe(self, session_id, probe):
        if self.pause_probe is probe:
            self.pause_probe = None

    async def execute_turn(self, session, request, **kwargs):
        self.calls.append(request.turn_id)
        self.messages.append([m.content for m in session.messages])
        self.entered.set()
        if self.finish is not None:
            await self.finish.wait()
        pause_reason = ""
        if self.pause_probe is not None:
            pause_requested, pause_reason = await self.pause_probe()
            self.paused = pause_requested
        context = ({"runtime_binding": request.runtime_binding.model_dump(mode="json")}
            if request.runtime_binding is not None else {})
        return RuntimeTurnResult(
            output_text="" if self.paused else "worker-result",
            events=[],
            tool_messages=[],
            approvals=[],
            pending_turn=(
                {"stage": "paused", "resume_at": "model_invoker", "turn_id": request.turn_id}
                if self.paused else {}
            ),
            snapshot=SessionSnapshot(
                id=str(uuid4()),
                session_id=session.id,
                version=len(self.calls),
                stage="paused" if self.paused else "completed",
                created_at=datetime.now(timezone.utc),
                graph_state={"turn_id": request.turn_id, "context_bundle": context,
                    "termination_reason": "paused" if self.paused else "completed",
                    "resume_at": "model_invoker" if self.paused else ""},
            ),
            state={"turn_id": request.turn_id, "context_bundle": context, "trace_id": "test-trace", "selected_agent_key": "default",
                "selected_agent_name": "Default", "selected_model_key": "test", "selected_model_name": "Test",
                "termination_reason": "interrupted" if self.interrupted else "paused" if self.paused else "completed",
                "control_state": "paused" if self.paused else "completed", "pause_reason": pause_reason})

    async def resume_turn(self, session, snapshot, **kwargs):
        turn_id = str(snapshot.graph_state.get("turn_id") or f"resume_{snapshot.id}")
        self.resume_calls.append((snapshot.id, kwargs.get("resume_reason")))
        return RuntimeTurnResult(
            output_text="worker-resume-result",
            events=[],
            tool_messages=[],
            approvals=[],
            pending_turn={},
            snapshot=SessionSnapshot(
                id=str(uuid4()),
                session_id=session.id,
                version=snapshot.version + 1,
                stage="completed",
                created_at=datetime.now(timezone.utc),
                graph_state={"turn_id": turn_id},
            ),
            state={
                "turn_id": turn_id,
                "trace_id": "test-trace",
                "selected_agent_key": "default",
                "selected_agent_name": "Default",
                "selected_model_key": "test",
                "selected_model_name": "Test",
                "termination_reason": "completed",
                "user_message": "original turn",
            },
        )

    async def resume_after_approval(self, session, approval, **kwargs):
        self.approval_calls.append(approval["id"])
        turn_id = str((session.metadata.get("pending_turn") or {}).get("turn_id") or "approval-turn")
        return RuntimeTurnResult(
            output_text="worker-approval-result",
            events=[],
            tool_messages=[],
            approvals=[],
            pending_turn={},
            snapshot=SessionSnapshot(
                id=str(uuid4()),
                session_id=session.id,
                version=2,
                stage="completed",
                created_at=datetime.now(timezone.utc),
                graph_state={"turn_id": turn_id},
            ),
            state={
                "turn_id": turn_id,
                "trace_id": "test-trace",
                "selected_agent_key": "default",
                "selected_agent_name": "Default",
                "selected_model_key": "test",
                "selected_model_name": "Test",
                "termination_reason": "completed",
                "user_message": "approved continuation",
            },
        )


def fixture_resources(settings, prefix, client=None):
    """Keep lease compensation in the same disposable namespace as its owner."""
    return RedisResourceLeaseManager(settings.database.redis_url, key_prefix=prefix, client=client,
        cleanup_stream=f"{prefix}:tasks:cleanup")


def build_services(settings, runtime, resources):
    store = PostgresSessionStore(settings)
    tasks = PostgresAgentTaskStore(settings, store)
    modes = ModeRegistry()
    sessions = SessionService(store, InputOrchestratorService(modes), runtime, modes,
        turn_execution_lease_seconds=settings.orchestration.turn_execution_lease_seconds,
        turn_execution_heartbeat_seconds=.1)
    sessions.set_agent_task_store(tasks)
    dispatcher = AgentTaskDispatcher(settings, tasks, sessions, resources)
    sessions.set_agent_task_dispatcher(dispatcher)
    return store, tasks, sessions, dispatcher


@pytest_asyncio.fixture
async def harness():
    if not LivePostgresTestConfig().run_live_postgres_tests:
        pytest.skip("requires real PostgreSQL and Redis")
    settings = get_settings().model_copy(deep=True)
    suffix = uuid4().hex[:12]
    # Freeze the tool relations before a model ledger captures its activity
    # source. Controlled-case Workers borrow these same parent-owned tables.
    fields = ("session", "message", "event", "snapshot", "approval", "task_outbox", "agent_task", "agent_attempt",
        "tool_job", "tool_artifact")
    tables = [f"agent_test_{field}_{suffix}" for field in fields]
    for field, table in zip(fields, tables):
        setattr(settings.database, f"postgres_{field}_table", table)
    tables.append(f"{settings.database.postgres_agent_task_table}_runtime")
    tables.extend(f"{settings.database.postgres_agent_task_table}_{kind}" for kind in ("interrupt", "decision"))
    tables.append(f"{settings.database.postgres_agent_task_table}_message_stage")
    prefix = f"agent_test_{suffix}"
    settings.orchestration.agent_task_stream = f"{prefix}:tasks:agent"
    settings.orchestration.agent_task_v2_stream = f"{prefix}:tasks:agent:v2"
    settings.orchestration.agent_task_control_poll_seconds = .05
    redis = Redis.from_url(settings.database.redis_url, decode_responses=True)
    resources = fixture_resources(settings, prefix, redis)
    await resources.connect()
    await resources.configure_quota(scope="resource_type", identifier="agent", limit=1)
    runtime = Runtime()
    store, tasks, sessions, dispatcher = build_services(settings, runtime, resources)
    outbox = PostgresTaskOutbox(settings)
    queue = RedisTaskQueue(
        settings.database.redis_url,
        stream=settings.orchestration.agent_task_stream,
        group="test",
        client=redis,
    )
    try:
        await store.initialize()
        await outbox.initialize()
        await tasks.initialize()
        await queue.connect()
        session_id = str(uuid4())
        await store.save_session(SessionRecord(
            id=session_id,
            title="Agent queue integration",
            status=SessionStatus.idle,
            session_mode=SessionMode.normal,
            runtime_mode=RuntimeMode.interactive,
            mode_key="default",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
        ))
        app = FastAPI()
        app.state.session_service, app.state.agent_task_dispatcher, app.state.settings = sessions, dispatcher, settings
        app.include_router(router)
        yield SimpleNamespace(**locals())
    finally:
        keys = [key async for key in redis.scan_iter(match=f"{prefix}:*")]
        if keys:
            await redis.delete(*keys)
        await redis.aclose()
        _drop_tables(settings, list(reversed(tables)))


@pytest_asyncio.fixture
async def dispatch_admission(harness):
    from datetime import timedelta

    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
    from src.schemas.framework_model_call import FrameworkModelBudget
    from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload

    h = harness
    h.calls = PostgresFrameworkModelCalls(h.settings)
    await h.calls.initialize()
    h.binding = make_binding(h.session_id, f"turn-{uuid4().hex}")
    h.command = make_command(h, h.binding)
    h.payload, h.message, h.key = make_payload(), make_message(h, h.binding), uuid4().hex
    h.budget = FrameworkModelBudget(
        max_calls=8,
        max_tokens=100_000,
        deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        model_config_fingerprints={"primary": h.binding.model_config_fingerprint},
    )
    try:
        yield h
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TABLE {h.calls.uploads_table}")
            cur.execute(f"DROP TABLE {h.calls.calls_table}")
            cur.execute(f"DROP TABLE {h.calls.budgets_table}")


def payload(content="first", key="client-1", **kwargs):
    return SendMessageRequest(content=content, metadata={"client_message_id": key}, **kwargs)


async def delivery(h, receipt):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table} WHERE event_key=%s",
            (f"agent_turn:{receipt.task.id}",))
        return QueuedTask("test-delivery", cur.fetchone()["payload"])


async def prepare_resumable_session(h):
    turn_id = f"turn-resume-{uuid4().hex[:8]}"
    session = await h.store.get_session(h.session_id)
    session.status = SessionStatus.interrupted
    session.metadata["pending_turn"] = {"turn_id": turn_id, "checkpoint": "durable"}
    session.metadata["control"] = {
        "control_state": "interrupted",
        "is_interrupted": True,
        "is_resumable": True,
    }
    await h.store.save_session(session)
    snapshot = SessionSnapshot(
        id=str(uuid4()),
        session_id=h.session_id,
        version=1,
        stage="interrupted",
        created_at=datetime.now(timezone.utc),
        graph_state={"turn_id": turn_id},
    )
    await h.store.save_snapshot(h.session_id, snapshot)
    return snapshot


async def prepare_pending_approval(h):
    turn_id = f"turn-approval-{uuid4().hex[:8]}"
    session = await h.store.get_session(h.session_id)
    session.status = SessionStatus.waiting_approval
    session.metadata["pending_turn"] = {
        "turn_id": turn_id,
        "pending_approval_ids": [],
    }
    session.metadata["control"] = {
        "control_state": "waiting_approval",
        "is_interrupted": False,
        "is_resumable": False,
    }
    await h.store.save_session(session)
    approval = ToolApprovalRequest(
        id=str(uuid4()),
        session_id=h.session_id,
        tool_key="browser.navigate",
        tool_name="Browser Navigate",
        reason="Navigate to the approved test page",
        status=ToolApprovalStatus.pending,
        created_at=datetime.now(timezone.utc),
        metadata={"approval_type": "tool"},
    )
    await h.store.save_approval(h.session_id, approval)
    return approval


@pytest.mark.asyncio
async def test_http_submission_is_atomic_idempotent_and_does_not_execute(harness):
    h = harness
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        responses = await asyncio.gather(*(
            client.post(
                f"/sessions/{h.session_id}/messages",
                json=payload().model_dump(mode="json"),
            )
            for _ in range(8)
        ))
        assert {r.status_code for r in responses} == {202}
        assert len({r.json()["task"]["id"] for r in responses}) == 1
        assert responses[0].json()["session"]["control_state"] == "queued"
        assert "lease_token" not in responses[0].json()["task"]
        conflict = await client.post(
            f"/sessions/{h.session_id}/messages",
            json=payload("different").model_dump(mode="json"),
        )
        assert conflict.status_code == 409
    assert h.runtime.calls == []
    assert len((await h.store.get_session(h.session_id)).messages) == 1
    assert len(await h.store.list_events(h.session_id)) == 1
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS count FROM {h.settings.database.postgres_task_outbox_table}")
        assert cur.fetchone()["count"] == 1


@pytest.mark.asyncio
async def test_legacy_pending_input_handoff_recovers_after_committed_submit_loses_ack(
    harness, monkeypatch
):
    h = harness
    session = await h.store.get_session(h.session_id)
    assert session is not None
    session.metadata["pending_input_queue"] = [
        PendingInputQueueEntry(
            id="legacy-entry-real-store",
            created_at=datetime.now(UTC),
            busy_status="running",
            queue_behavior="enqueue_if_busy",
            interrupt_policy="wait_for_active_turn",
            payload=SendMessageRequest(content="legacy queued content"),
            metadata={"turn_id": "legacy-turn-real-store"},
        ).model_dump(mode="python")
    ]
    await h.store.save_session(session)

    original_submit = h.tasks.submit
    submission_count = 0

    async def commit_then_lose_ack(command, payload, message, *, idempotency_key):
        nonlocal submission_count
        submission_count += 1
        task = await original_submit(
            command,
            payload,
            message,
            idempotency_key=idempotency_key,
        )
        if submission_count == 1:
            raise RuntimeError("injected post-commit acknowledgement loss")
        return task

    monkeypatch.setattr(h.tasks, "submit", commit_then_lose_ack)

    await h.sessions._drain_pending_inputs(h.session_id)
    retained = await h.store.get_session(h.session_id)
    assert retained is not None
    assert [
        item.id for item in h.sessions._get_pending_input_queue(retained)
    ] == ["legacy-entry-real-store"]
    assert len(await h.tasks.list_session(h.session_id)) == 1

    await h.sessions._drain_pending_inputs(h.session_id)
    recovered = await h.store.get_session(h.session_id)
    assert recovered is not None
    assert recovered.metadata.get("pending_input_queue", []) == []
    assert submission_count == 2
    assert len(await h.tasks.list_session(h.session_id)) == 1
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT count(*) AS count FROM {h.settings.database.postgres_task_outbox_table}"
        )
        assert cur.fetchone()["count"] == 1


@pytest.mark.asyncio
async def test_http_resume_is_atomic_idempotent_and_runs_only_in_worker(harness):
    h = harness
    snapshot = await prepare_resumable_session(h)
    resume = ResumeSessionRequest(
        reason="continue the checkpoint",
        source="test",
        client_request_id="resume-request-1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=h.app),
        base_url="http://test",
    ) as client:
        responses = await asyncio.gather(
            *(
                client.post(
                    f"/sessions/{h.session_id}/resume",
                    json=resume.model_dump(mode="json"),
                )
                for _ in range(6)
            )
        )
    assert {response.status_code for response in responses} == {202}
    task_ids = {response.json()["task"]["id"] for response in responses}
    assert len(task_ids) == 1
    body = responses[0].json()
    assert body["task"]["operation"] == "manual_resume"
    assert body["task"]["reference_id"] == snapshot.id
    assert body["session"]["control_state"] == "queued"
    assert body["session"]["is_resumable"] is False
    assert h.runtime.resume_calls == []
    assert (await h.store.get_session(h.session_id)).messages == []
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT count(*) AS count FROM {h.settings.database.postgres_task_outbox_table}"
        )
        assert cur.fetchone()["count"] == 1

    receipt = SimpleNamespace(task=SimpleNamespace(id=next(iter(task_ids))))
    assert await h.outbox.relay_once(h.queue) == 1
    worker = RedisTaskWorker(
        h.queue,
        consumer="resume-worker",
        handler=lambda item: h.dispatcher.handle(item, worker_id="resume-worker"),
        block_ms=0,
    )
    assert await worker.run_once() == 1
    completed = await h.tasks.get(receipt.task.id)
    assert completed.status == "completed"
    assert completed.operation == "manual_resume"
    assert completed.user_message_id is None
    assert h.runtime.resume_calls == [(snapshot.id, "continue the checkpoint")]
    session = await h.store.get_session(h.session_id)
    assert [message.content for message in session.messages] == ["worker-resume-result"]
    assert "turn_lease_token" not in session.metadata
    tasks_before = await h.tasks.list_session(h.session_id)
    events_before = await h.store.list_events(h.session_id)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        late = await client.post(f"/sessions/{h.session_id}/resume", json=resume.model_dump(mode="json"))
        assert late.status_code == 202, late.text
        assert late.json()["task"]["id"] == completed.id
        assert late.json()["task"]["status"] == "completed"
        conflict = await client.post(f"/sessions/{h.session_id}/resume",
            json={**resume.model_dump(mode="json"), "source": "different-source"})
        assert conflict.status_code == 409, conflict.text
    assert await h.tasks.list_session(h.session_id) == tasks_before
    assert await h.store.list_events(h.session_id) == events_before
    assert await h.store.get_session(h.session_id) == session
    assert h.runtime.resume_calls == [(snapshot.id, "continue the checkpoint")]
    # A subsequent pause is a different intent. Reusing the old key must not
    # resume it; a fresh key is admitted by the unchanged transaction path.
    next_snapshot = await prepare_resumable_session(h)
    old = await h.dispatcher.submit_resume(h.session_id, resume)
    assert old.task == AgentTaskRecord.model_validate(completed.model_dump())
    new = await h.dispatcher.submit_resume(h.session_id, resume.model_copy(update={"client_request_id": "next-resume"}))
    assert new.task.id != completed.id and new.task.reference_id == next_snapshot.id


@pytest.mark.asyncio
async def test_resume_receipt_miss_does_not_lose_a_concurrently_completed_request(harness, monkeypatch):
    h = harness
    snapshot = await prepare_resumable_session(h)
    payload = ResumeSessionRequest(reason="concurrent continue", client_request_id="resume-race")
    reached, release = asyncio.Event(), asyncio.Event()
    require_snapshot = h.sessions._require_resume_snapshot

    async def delayed_snapshot(session_id):
        reached.set()
        await release.wait()
        return await require_snapshot(session_id)

    monkeypatch.setattr(h.sessions, "_require_resume_snapshot", delayed_snapshot)
    loser = asyncio.create_task(h.dispatcher.submit_resume(h.session_id, payload))
    try:
        await asyncio.wait_for(reached.wait(), 5)
        monkeypatch.setattr(h.sessions, "_require_resume_snapshot", require_snapshot)
        winner = await h.dispatcher.submit_resume(h.session_id, payload)
        assert await h.outbox.relay_once(h.queue) == 1
        worker = RedisTaskWorker(h.queue, consumer="resume-race-worker",
            handler=lambda item: h.dispatcher.handle(item, worker_id="resume-race-worker"), block_ms=0)
        assert await worker.run_once() == 1
        completed = await h.tasks.get(winner.task.id)
        assert completed.status == "completed"
        events = await h.store.list_events(h.session_id)
        release.set()
        assert (await asyncio.wait_for(loser, 5)).task == AgentTaskRecord.model_validate(completed.model_dump())
        assert await h.store.list_events(h.session_id) == events
        assert await h.tasks.list_session(h.session_id) == [completed]
        assert h.runtime.resume_calls == [(snapshot.id, "concurrent continue")]
    finally:
        release.set()
        await asyncio.gather(loser, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("input_hash", "0" * 64), ("reference_id", "foreign-snapshot")])
async def test_resume_receipt_rejects_drift_without_creating_work(harness, field, value):
    h = harness
    await prepare_resumable_session(h)
    payload = ResumeSessionRequest(client_request_id="resume-drift")
    receipt = await h.dispatcher.submit_resume(h.session_id, payload)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.tasks._tasks} SET {field}=%s WHERE id=%s", (value, receipt.task.id))
    before = await h.tasks.list_session(h.session_id)
    events = await h.store.list_events(h.session_id)
    with pytest.raises(AgentSubmissionConflict, match="different resume input"):
        await h.dispatcher.submit_resume(h.session_id, payload)
    assert await h.tasks.list_session(h.session_id) == before
    assert await h.store.list_events(h.session_id) == events
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS count FROM {h.settings.database.postgres_task_outbox_table}")
        assert cur.fetchone()["count"] == 1


@pytest.mark.asyncio
async def test_resume_checkpoint_change_fails_without_replaying_runtime(harness):
    h = harness
    original = await prepare_resumable_session(h)
    receipt = await h.dispatcher.submit_resume(
        h.session_id,
        ResumeSessionRequest(client_request_id="resume-stale"),
    )
    await h.store.save_snapshot(
        h.session_id,
        SessionSnapshot(
            id=str(uuid4()),
            session_id=h.session_id,
            version=original.version + 1,
            stage="completed",
            created_at=datetime.now(timezone.utc),
            graph_state={"turn_id": original.graph_state["turn_id"]},
        ),
    )
    await h.dispatcher.handle(await delivery(h, receipt), worker_id="resume-worker")
    failed = await h.tasks.get(receipt.task.id)
    assert failed.status == "failed"
    assert failed.error_code == "resume_checkpoint_changed"
    assert failed.attempt_no == 0
    assert h.runtime.resume_calls == []


@pytest.mark.asyncio
async def test_duplicate_running_resume_cannot_fail_the_active_owner(harness):
    h = harness
    original = await prepare_resumable_session(h)
    receipt = await h.dispatcher.submit_resume(
        h.session_id,
        ResumeSessionRequest(client_request_id="resume-running-duplicate"),
    )
    claimed = await h.tasks.claim(receipt.task.id, worker_id="active-resume-worker")
    await h.tasks.begin(
        claimed,
        resource_id=f"turn:{receipt.task.id}",
        fencing_token=1,
    )
    await h.store.save_snapshot(
        h.session_id,
        SessionSnapshot(
            id=str(uuid4()),
            session_id=h.session_id,
            version=original.version + 1,
            stage="completed",
            created_at=datetime.now(timezone.utc),
            graph_state={"turn_id": original.graph_state["turn_id"]},
        ),
    )
    with pytest.raises(TaskDeferred, match="owned by another worker"):
        await h.dispatcher.handle(
            await delivery(h, receipt),
            worker_id="duplicate-worker",
        )
    still_running = await h.tasks.get(receipt.task.id)
    assert still_running.status == "running"
    assert still_running.worker_id == "active-resume-worker"


@pytest.mark.asyncio
async def test_http_approval_resolution_is_atomic_idempotent_and_worker_owned(harness):
    h = harness
    approval = await prepare_pending_approval(h)
    payload = ApprovalDecisionRequest(
        decision=ToolApprovalStatus.approved,
        reason="approved for the controlled test",
        client_request_id="approval-request-1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=h.app),
        base_url="http://test",
    ) as client:
        responses = await asyncio.gather(
            *(
                client.post(
                    f"/sessions/{h.session_id}/approvals/{approval.id}",
                    json=payload.model_dump(mode="json"),
                )
                for _ in range(6)
            )
        )
    assert {response.status_code for response in responses} == {202}
    task_ids = {
        response.json()["task"]["id"]
        for response in responses
        if "task" in response.json()
    }
    assert len(task_ids) == 1
    task_id = next(iter(task_ids))
    body = responses[0].json()
    assert body["task"]["operation"] == "approval_resume"
    assert body["task"]["reference_id"] == approval.id
    assert h.runtime.approval_calls == []
    approvals = await h.store.list_approvals(h.session_id)
    assert approvals[0].status == ToolApprovalStatus.approved
    events = await h.store.list_events(h.session_id)
    assert [event.type for event in events].count("approval.resolved") == 1
    assert [event.type for event in events].count("approval.continuation_queued") == 1
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT count(*) AS count FROM {h.settings.database.postgres_task_outbox_table}"
        )
        assert cur.fetchone()["count"] == 1
    assert await h.outbox.relay_once(h.queue) == 1
    worker = RedisTaskWorker(
        h.queue,
        consumer="approval-worker",
        handler=lambda item: h.dispatcher.handle(item, worker_id="approval-worker"),
        block_ms=0,
    )
    assert await worker.run_once() == 1
    completed = await h.tasks.get(task_id)
    assert completed.status == "completed"
    assert completed.operation == "approval_resume"
    assert completed.user_message_id is None
    assert h.runtime.approval_calls == [approval.id]
    session = await h.store.get_session(h.session_id)
    assert session.messages[-1].content == "worker-approval-result"
    assert "turn_lease_token" not in session.metadata


@pytest.mark.asyncio
async def test_headless_http_submission_creates_session_task_and_outbox_atomically(harness):
    h = harness
    request = HeadlessExecutionRequest(
        title="Headless durable task",
        content="execute in an independent worker",
        client_request_id="headless-request-1",
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=h.app),
        base_url="http://test",
    ) as client:
        responses = await asyncio.gather(
            *(
                client.post(
                    "/sessions/headless/execute",
                    json=request.model_dump(mode="json"),
                )
                for _ in range(6)
            )
        )
        conflict = await client.post(
            "/sessions/headless/execute",
            json=request.model_copy(update={"content": "different"}).model_dump(mode="json"),
        )
    assert {response.status_code for response in responses} == {202}
    assert conflict.status_code == 409
    task_ids = {response.json()["task"]["id"] for response in responses}
    session_ids = {response.json()["task"]["session_id"] for response in responses}
    assert len(task_ids) == len(session_ids) == 1
    task_id, session_id = next(iter(task_ids)), next(iter(session_ids))
    assert session_id != h.session_id
    assert responses[0].json()["session"]["runtime_mode"] == "headless"
    assert h.runtime.calls == []
    session = await h.store.get_session(session_id)
    assert [message.content for message in session.messages] == [request.content]
    events = await h.store.list_events(session_id)
    assert [event.type for event in events] == ["session.created", "input.queued"]
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(
            f"SELECT count(*) AS count FROM {h.settings.database.postgres_task_outbox_table} "
            "WHERE event_key=%s",
            (f"agent_turn:{task_id}",),
        )
        assert cur.fetchone()["count"] == 1

    assert await h.outbox.relay_once(h.queue) == 1
    worker = RedisTaskWorker(
        h.queue,
        consumer="headless-worker",
        handler=lambda item: h.dispatcher.handle(item, worker_id="headless-worker"),
        block_ms=0,
    )
    assert await worker.run_once() == 1
    completed = await h.tasks.get(task_id)
    assert completed.status == "completed"
    assert h.runtime.calls == [completed.turn_id]
    persisted = await h.store.get_session(session_id)
    assert [message.content for message in persisted.messages] == [
        request.content,
        "worker-result",
    ]


@pytest.mark.asyncio
async def test_headless_transaction_failure_rolls_back_new_session(harness, monkeypatch):
    h = harness

    def fail(*args, **kwargs):
        raise RuntimeError("injected headless event failure")

    monkeypatch.setattr(h.store, "append_event_in_transaction", fail)
    with pytest.raises(RuntimeError, match="headless event failure"):
        await h.dispatcher.submit_headless(
            HeadlessExecutionRequest(
                content="must roll back",
                client_request_id="headless-rollback",
            )
        )
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS count FROM {h.settings.database.postgres_session_table}")
        assert cur.fetchone()["count"] == 1
        cur.execute(f"SELECT count(*) AS count FROM {h.settings.database.postgres_agent_task_table}")
        assert cur.fetchone()["count"] == 0
        cur.execute(f"SELECT count(*) AS count FROM {h.settings.database.postgres_task_outbox_table}")
        assert cur.fetchone()["count"] == 0


@pytest.mark.asyncio
async def test_submission_failure_rolls_back_input_event_and_outbox(harness, monkeypatch):
    h = harness
    def fail(*args, **kwargs):
        raise RuntimeError("injected event transaction failure")
    monkeypatch.setattr(h.store, "append_event_in_transaction", fail)
    with pytest.raises(RuntimeError, match="injected"):
        await h.dispatcher.submit(h.session_id, payload())
    assert await h.tasks.list_session(h.session_id) == []
    assert (await h.store.get_session(h.session_id)).messages == []
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS count FROM {h.settings.database.postgres_task_outbox_table}")
        assert cur.fetchone()["count"] == 0


@pytest.mark.asyncio
async def test_finalizing_old_session_snapshot_does_not_rewind_renewed_lease(harness):
    h = harness
    receipt = await h.dispatcher.submit(h.session_id, payload())
    claim = await h.tasks.claim(receipt.task.id, worker_id="worker-a")
    old = await h.store.get_session(h.session_id)
    assert await h.store.renew_turn_execution(h.session_id, claim.lease_token, 300)
    renewed = (await h.store.get_session(h.session_id)).metadata["turn_lease_expires_at"]
    await h.store.save_session(old, turn_lease_token=claim.lease_token)
    assert (await h.store.get_session(h.session_id)).metadata["turn_lease_expires_at"] == renewed


@pytest.mark.asyncio
async def test_worker_commits_result_before_ack_and_ignores_duplicate_delivery(harness):
    h = harness
    with bind_request_context(
        request_id="req-agent-test",
        trace_id="trace-agent-test",
        run_id="run-agent-test",
        run_item_id="item-agent-test",
    ):
        receipt = await h.dispatcher.submit(h.session_id, payload())
    assert receipt.task.request_id == "req-agent-test"
    assert receipt.task.trace_id == "trace-agent-test"
    assert receipt.task.run_id == "run-agent-test"
    assert receipt.task.run_item_id == "item-agent-test"
    assert receipt.task.priority == 50
    assert await h.outbox.relay_once(h.queue) == 1
    worker = RedisTaskWorker(
        h.queue,
        consumer="worker-a",
        handler=lambda task: h.dispatcher.handle(task, worker_id="worker-a"),
        block_ms=0,
    )
    assert await worker.run_once() == 1
    await h.dispatcher.handle(await delivery(h, receipt), worker_id="worker-b")
    assert h.runtime.calls == [receipt.task.turn_id]
    completed = await h.tasks.get(receipt.task.id)
    assert completed.status == "completed"
    assert completed.resource_id == f"turn:{receipt.task.id}"
    assert completed.fencing_token is not None
    assert (await h.queue._client.xpending(h.queue.stream, h.queue.group))["pending"] == 0
    session = await h.store.get_session(h.session_id)
    assert [m.content for m in session.messages] == ["first", "worker-result"]
    assert "turn_lease_token" not in session.metadata
    events = await h.store.list_events(h.session_id)
    assert all(
        e.attempt_id
        and e.worker_id == "worker-a"
        and e.run_id == "run-agent-test"
        and e.run_item_id == "item-agent-test"
        and e.resource_id == f"turn:{receipt.task.id}"
        for e in events
        if e.type == "turn.started"
    )


@pytest.mark.asyncio
async def test_worker_result_commit_renewal_keeps_atomic_redis_diagnostics(harness, monkeypatch, caplog):
    h = harness
    receipt = await h.dispatcher.submit(h.session_id, payload())
    assert await h.outbox.relay_once(h.queue) == 1
    h.settings.orchestration.agent_task_control_poll_seconds = 60

    async def lost_with_diagnostics(lease, *, lease_seconds):
        return ResourceLeaseRenewal(
            renewed=False,
            reason="lease_missing",
            operation_seconds=0.125,
            redis_time_ms=1_795_552_201_234,
            pttl_before_ms=-2,
            pttl_after_ms=-2,
        )

    monkeypatch.setattr(h.resources, "renew_with_diagnostics", lost_with_diagnostics)
    caplog.set_level("WARNING", logger="src.application.orchestration.agent_task_dispatcher")
    with pytest.raises(TaskDeferred):
        await h.dispatcher.handle(await delivery(h, receipt), worker_id="worker-a")

    record, = [item for item in caplog.records
        if item.getMessage() == "agent_task_resource_renew_failed"]
    assert record.monitor_operation == "result_commit_admission_renew"
    assert record.lease_renew_reason == "lease_missing"
    assert record.lease_renew_operation_seconds == pytest.approx(0.125)
    assert record.lease_redis_time_ms == 1_795_552_201_234
    assert record.lease_pttl_before_ms == record.lease_pttl_after_ms == -2
    assert await h.resources.list_active() == []


@pytest.mark.asyncio
async def test_admission_wait_creates_new_attempt_and_fifo_excludes_future_input(harness):
    h = harness
    first = await h.dispatcher.submit(h.session_id, payload())
    second = await h.dispatcher.submit(h.session_id, payload("second", "client-2", submit_mode="queued"))
    second_delivery = await delivery(h, second)
    with pytest.raises(TaskDeferred):
        await h.dispatcher.handle(second_delivery, worker_id="worker-b")
    occupied = await h.resources.acquire(
        resource_type="agent",
        resource_id="occupied",
        worker_id="other-worker",
        lease_seconds=30,
    )
    command = await delivery(h, first)
    with pytest.raises(TaskDeferred):
        await h.dispatcher.handle(command, worker_id="worker-a")
    waiting = await h.tasks.get(first.task.id)
    assert waiting.status == "waiting_resource" and waiting.waiting_reason
    assert (await h.store.get_session(h.session_id)).status == SessionStatus.idle
    assert h.runtime.calls == []
    await h.resources.retire(occupied)
    await h.dispatcher.handle(command, worker_id="worker-a")
    completed = await h.tasks.get(first.task.id)
    assert completed.attempt_id != waiting.attempt_id and completed.attempt_no == 2
    await h.dispatcher.handle(second_delivery, worker_id="worker-b")
    assert "second" not in h.runtime.messages[0]
    assert "second" in h.runtime.messages[1]
    assert not h.sessions._queue_drain_tasks


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
async def test_expired_owner_retries_only_before_runtime_started(harness, started):
    h = harness
    receipt = await h.dispatcher.submit(h.session_id, payload())
    claim = await h.tasks.claim(receipt.task.id, worker_id="dead-worker")
    if started:
        await h.tasks.begin(
            claim,
            resource_id=f"turn:{receipt.task.id}",
            fencing_token=1,
        )
    assert await h.store.renew_turn_execution(h.session_id, claim.lease_token, 0)
    await h.dispatcher.handle(await delivery(h, receipt), worker_id="recovery-worker")
    result = await h.tasks.get(receipt.task.id)
    assert result.status == ("recovery_required" if started else "completed")
    assert len(h.runtime.calls) == (0 if started else 1)
    assert result.attempt_no == (1 if started else 2)


@pytest.mark.asyncio
async def test_other_api_instance_can_interrupt_worker_and_cancel_queued_input(harness):
    h = harness
    receipt = await h.dispatcher.submit(h.session_id, payload())
    h.runtime.finish = asyncio.Event()
    running = asyncio.create_task(h.dispatcher.handle(await delivery(h, receipt), worker_id="worker-a"))
    try:
        await asyncio.wait_for(h.runtime.entered.wait(), 3)
        _, _, _, api = build_services(h.settings, Runtime(), h.resources)
        await api.interrupt(h.session_id, InterruptSessionRequest())
        await asyncio.wait_for(running, 3)
        assert (await h.tasks.get(receipt.task.id)).status == "interrupted"
        queued = await api.submit(h.session_id, payload("next", "client-2", submit_mode="queued"))
        await api.interrupt(h.session_id, InterruptSessionRequest())
        assert (await h.tasks.get(queued.task.id)).status == "cancelled"
        await h.dispatcher.handle(await delivery(h, queued), worker_id="worker-a")
        assert len(h.runtime.calls) == 1
    finally:
        h.runtime.finish.set()
        running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_other_api_instance_persists_pause_then_resumes_same_checkpoint(harness):
    h = harness
    receipt = await h.dispatcher.submit(h.session_id, payload())
    h.runtime.finish = asyncio.Event()
    running = asyncio.create_task(h.dispatcher.handle(await delivery(h, receipt), worker_id="worker-pause"))
    try:
        await asyncio.wait_for(h.runtime.entered.wait(), 3)
        _, _, _, api = build_services(h.settings, Runtime(), h.resources)
        original_dispatcher = h.app.state.agent_task_dispatcher
        h.app.state.agent_task_dispatcher = api
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=h.app), base_url="http://test",
            ) as client:
                pause_response = await client.post(
                    f"/sessions/{h.session_id}/pause",
                    json=PauseSessionRequest(
                        reason="stop after the current graph operation", source="test",
                    ).model_dump(mode="json"),
                )
        finally:
            h.app.state.agent_task_dispatcher = original_dispatcher
        assert pause_response.status_code == 200, pause_response.text
        assert pause_response.json()["control_state"] == "pause_requested"
        assert pause_response.json()["is_interrupted"] is False
        h.runtime.finish.set()
        await asyncio.wait_for(running, 3)

        paused_task = await h.tasks.get(receipt.task.id)
        paused_session = await h.store.get_session(h.session_id)
        assert paused_task.status == "paused"
        assert paused_task.pause_requested is True
        assert paused_task.pause_reason == "stop after the current graph operation"
        assert paused_session.status == SessionStatus.paused
        assert paused_session.metadata["pending_turn"]["stage"] == "paused"
        assert paused_session.metadata["pending_turn"]["resume_at"] == "model_invoker"
        detail = await h.sessions.get_session(h.session_id)
        assert detail.is_resumable is True and detail.is_interrupted is False
        assert h.runtime.calls == [receipt.task.turn_id]

        with pytest.raises(AgentSubmissionConflict, match="paused"):
            await h.dispatcher.submit(
                h.session_id,
                payload(content="do not overtake the paused turn", key="queued-while-paused", submit_mode="queued"),
            )

        paused_snapshot = await h.store.get_latest_snapshot(h.session_id)
        resumed = await h.dispatcher.submit_resume(
            h.session_id,
            ResumeSessionRequest(reason="continue the paused graph", client_request_id="resume-after-pause"),
        )
        assert resumed.task.reference_id == paused_snapshot.id
        assert resumed.task.operation == "manual_resume"
        await h.dispatcher.handle(await delivery(h, resumed), worker_id="worker-resume-pause")
        resumed_task = await h.tasks.get(resumed.task.id)
        assert resumed_task.status == "completed"
        assert h.runtime.resume_calls == [(paused_snapshot.id, "continue the paused graph")]
        assert (await h.store.get_session(h.session_id)).status == SessionStatus.completed
    finally:
        h.runtime.finish.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_pause_request_is_rejected_when_session_already_has_queued_input(harness):
    h = harness
    receipt = await h.dispatcher.submit(h.session_id, payload())
    h.runtime.finish = asyncio.Event()
    running = asyncio.create_task(h.dispatcher.handle(
        await delivery(h, receipt), worker_id="worker-pause-with-queued-input",
    ))
    try:
        await asyncio.wait_for(h.runtime.entered.wait(), 3)
        queued = await h.dispatcher.submit(
            h.session_id,
            payload(content="already queued", key="queued-before-pause", submit_mode="queued"),
        )
        assert queued.task.status == "queued"

        with pytest.raises(AgentSubmissionConflict, match="queued"):
            await h.dispatcher.pause(
                h.session_id,
                PauseSessionRequest(reason="do not reorder queued work", source="test"),
            )

        task = await h.tasks.get(receipt.task.id)
        assert task.pause_requested is False
        h.runtime.finish.set()
        await asyncio.wait_for(running, 3)
    finally:
        h.runtime.finish.set()
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)


def _run_agent_worker(settings, prefix, entered=None, release=None):
    async def run():
        resources = fixture_resources(settings, prefix)
        await resources.connect()
        runtime = Runtime()
        if release is not None:
            if entered is None:
                raise ValueError("A streaming Worker probe requires its entered signal")

            class StreamingRuntime(Runtime):
                async def execute_turn(self, session, request, **kwargs):
                    state = {
                        "session_id": session.id,
                        "turn_id": request.turn_id,
                        "trace_id": "independent-worker-sse-probe",
                    }
                    event_queue = kwargs["event_queue"]
                    with graph_event_scope(event_queue):
                        append_graph_event(
                            state,
                            "test.worker.execution_started",
                            "test.worker",
                            "The independent Worker entered the persistent task.",
                        )
                    entered.set()
                    if not await asyncio.to_thread(release.wait, 20):
                        raise TimeoutError("The SSE probe did not release its Worker runtime.")
                    with graph_event_scope(event_queue):
                        append_graph_event(
                            state,
                            "test.worker.execution_finished",
                            "test.worker",
                            "The independent Worker finished the persistent task.",
                        )
                    result = await super().execute_turn(session, request, **kwargs)
                    result.events = RuntimeService._events_from_log(
                        object(), session.id, state["event_log"]
                    )
                    result.state["event_log"] = state["event_log"]
                    return result

            runtime = StreamingRuntime()
        elif entered is not None:
            class BlockingRuntime(Runtime):
                async def execute_turn(self, *args, **kwargs):
                    entered.set()
                    await asyncio.Event().wait()
            runtime = BlockingRuntime()
        _, _, _, dispatcher = build_services(settings, runtime, resources)
        queue = RedisTaskQueue(
            settings.database.redis_url,
            stream=settings.orchestration.agent_task_stream,
            group="test",
        )
        await queue.connect()
        try:
            worker = RedisTaskWorker(
                queue,
                consumer="separate-worker",
                handler=lambda task: dispatcher.handle(
                    task,
                    worker_id="separate-worker",
                ),
                block_ms=1,
            )
            assert await worker.run_once() == 1
        finally:
            await queue.close()
            await resources.close()
    asyncio.run(run())


@pytest.mark.asyncio
async def test_separate_worker_process_executes_persisted_api_input(harness):
    h = harness
    receipt = await h.dispatcher.submit(h.session_id, payload())
    assert await h.outbox.relay_once(h.queue) == 1
    process = multiprocessing.get_context("spawn").Process(target=worker_process, args=(h.settings, h.prefix))
    try:
        process.start()
        await asyncio.to_thread(process.join, 15)
        assert process.exitcode == 0
        result = await h.tasks.get(receipt.task.id)
        assert result.status == "completed" and result.worker_id == "separate-worker"
        assert (await h.store.get_session(h.session_id)).messages[-1].content == "worker-result"
        assert h.runtime.calls == []
    finally:
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 5)


@pytest.mark.asyncio
async def test_separate_worker_task_survives_real_sse_disconnect_and_resumes_from_cursor(
    harness, caplog
):
    h = harness
    h.settings.orchestration.session_sse_poll_seconds = 0.01
    context = multiprocessing.get_context("spawn")
    entered, release = context.Event(), context.Event()
    process = context.Process(
        target=worker_process,
        args=(h.settings, h.prefix, entered, release),
    )
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(h.app, log_level="warning", lifespan="off"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    connected = asyncio.Event()
    event_url = f"http://127.0.0.1:{port}/sessions/{h.session_id}/events"
    caplog.set_level("INFO", logger="src.api.routes.sessions")

    async def receive_until(client, expected_type, *, headers=None):
        received = []
        async with client.stream("GET", event_url, headers=headers) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["x-accel-buffering"] == "no"
            connected.set()
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                value = json.loads(line[6:])
                received.append(value)
                if value["type"] == expected_type:
                    return received
        raise AssertionError(f"SSE closed before {expected_type!r} was delivered")

    try:
        async def wait_for_server():
            while not server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_server(), 5)
        async with httpx.AsyncClient(timeout=httpx.Timeout(15)) as client:
            submitted = await client.post(
                f"http://127.0.0.1:{port}/sessions/{h.session_id}/messages",
                json=payload("disconnect while a Worker is running").model_dump(mode="json"),
            )
            assert submitted.status_code == 202, submitted.text
            task_id = submitted.json()["task"]["id"]
            assert await h.outbox.relay_once(h.queue) == 1

            disconnect_count = sum(
                record.message == "session_sse_disconnected"
                and getattr(record, "session_id", None) == h.session_id
                for record in caplog.records
            )
            received_task = asyncio.create_task(
                receive_until(client, "test.worker.execution_started")
            )
            await asyncio.wait_for(connected.wait(), 5)
            process.start()
            assert await asyncio.to_thread(entered.wait, 15)
            first_reader_events = await asyncio.wait_for(received_task, 10)
            marker = first_reader_events[-1]
            assert marker["type"] == "test.worker.execution_started"

            async def wait_for_disconnect():
                while sum(
                    record.message == "session_sse_disconnected"
                    and getattr(record, "session_id", None) == h.session_id
                    for record in caplog.records
                ) <= disconnect_count:
                    await asyncio.sleep(0.01)

            await asyncio.wait_for(wait_for_disconnect(), 5)
            running = await h.tasks.get(task_id)
            assert running.status == "running"
            assert process.is_alive(), "Client disconnect must not stop the independent Worker"
            assert not release.is_set()

            release.set()
            await asyncio.to_thread(process.join, 15)
            assert process.exitcode == 0
            completed = await h.tasks.get(task_id)
            assert completed.status == "completed"
            assert completed.worker_id == "separate-worker"
            assert h.runtime.calls == [], "The task must execute only in the child Worker process"

            resumed_events = await asyncio.wait_for(
                receive_until(
                    client,
                    "turn.completed",
                    headers={"Last-Event-ID": marker["id"]},
                ),
                10,
            )

        resumed_types = [item["type"] for item in resumed_events]
        assert "test.worker.execution_finished" in resumed_types
        assert resumed_types[-1] == "turn.completed"
        assert all(item["id"] != marker["id"] for item in resumed_events)
        persisted = await h.store.list_events(h.session_id)
        assert sum(item.id == marker["id"] for item in persisted) == 1
        assert any(item.type == "turn.completed" for item in persisted)
    finally:
        release.set()
        if process.pid is not None and process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 5)
        server.should_exit = True
        await asyncio.wait_for(serving, 5)
        listener.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("control_action", ["disconnect", "interrupt"])
async def test_official_graph_worker_stream_survives_sse_disconnect_and_resumes_from_cursor(
    dispatch_admission, caplog, control_action
):
    import select
    from copy import deepcopy
    from threading import Event
    from time import monotonic

    from src.application.models.framework_model_call_policy import model_config_fingerprint
    from src.schemas.model_config import ModelCapabilities
    from tests.test_framework_application_projection import worker_waiting_after_application_commit
    from tests.test_framework_chat_models import _config, _provider
    from tests.test_runtime_binding_persistence import make_command

    h = dispatch_admission
    h.settings.orchestration.session_sse_poll_seconds = 0.05
    h.settings.orchestration.resource_default_lease_seconds = 30
    context = multiprocessing.get_context("spawn")
    first_chunk_sent, release_provider, provider_body_finished, provider_connection_closed = (
        Event(), Event(), Event(), Event(),
    )
    process = None
    later_process = None
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    port = listener.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(h.app, log_level="warning", lifespan="off"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    connected = asyncio.Event()
    event_url = f"http://127.0.0.1:{port}/sessions/{h.session_id}/events"
    caplog.set_level("INFO", logger="src.api.routes.sessions")
    reader_task = None

    def split_stream(events):
        assert len(events) == 1
        first, second, terminal = (deepcopy(events[0]) for _ in range(3))
        first["choices"][0].update(delta={"role": "assistant", "content": "fixture "}, finish_reason=None)
        second["choices"][0].update(delta={"content": "answer"}, finish_reason=None)
        terminal["choices"][0].update(delta={}, finish_reason="stop")
        return [first, second, terminal]

    def release_between_chunks(handler, raw):
        chunks = raw.split(b"\n\n")
        first, *remaining = chunks
        handler.wfile.write(first + b"\n\n")
        handler.wfile.flush()
        first_chunk_sent.set()
        try:
            deadline = monotonic() + 30
            while not release_provider.is_set():
                if monotonic() >= deadline:
                    raise TimeoutError("The official graph SSE probe did not release its local model response.")
                if release_provider.wait(0.05):
                    break
                readable, _, _ = select.select([handler.connection], [], [], 0)
                if not readable:
                    continue
                try:
                    peer_data = handler.connection.recv(1, socket.MSG_PEEK)
                except (ConnectionAbortedError, ConnectionResetError):
                    provider_connection_closed.set()
                    break
                if not peer_data:
                    provider_connection_closed.set()
                    break
            if provider_connection_closed.is_set():
                return
            for chunk in remaining:
                if chunk:
                    handler.wfile.write(chunk + b"\n\n")
                    handler.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            # A user interrupt may close the SDK's in-flight HTTP response.
            pass
        finally:
            provider_body_finished.set()

    async def receive_until(client, expected_type, *, headers=None):
        received = []
        async with client.stream("GET", event_url, headers=headers) as response:
            assert response.status_code == 200
            assert response.headers["content-type"].startswith("text/event-stream")
            assert response.headers["x-accel-buffering"] == "no"
            connected.set()
            async for line in response.aiter_lines():
                if not line.startswith("data: "):
                    continue
                value = json.loads(line[6:])
                received.append(value)
                if value["type"] == expected_type:
                    return received
        raise AssertionError(f"SSE closed before {expected_type!r} was delivered")

    try:
        async def wait_for_server():
            while not server.started:
                if serving.done():
                    await serving
                await asyncio.sleep(0.01)

        await asyncio.wait_for(wait_for_server(), 5)
        with _provider("openai_chat_completions", stream_events=split_stream,
                write_body=release_between_chunks) as (url, requests):
            config = _config("openai_chat_completions", url, key="primary",
                capabilities=ModelCapabilities(streaming=True))
            h.binding = h.binding.model_copy(update={
                "model_config_fingerprint": model_config_fingerprint(config),
            })
            h.command = make_command(h, h.binding)
            h.payload = h.payload.model_copy(update={
                "model_key": config.key,
                "mode_key": "code_review",
            })
            h.budget = h.budget.model_copy(update={
                "model_config_fingerprints": {config.key: h.binding.model_config_fingerprint},
            })
            original = await h.tasks.submit_v2(
                h.command,
                h.payload,
                h.message,
                idempotency_key=h.key,
                model_budget=h.budget,
            )
            queue = RedisTaskQueue(
                h.settings.database.redis_url,
                stream=h.settings.orchestration.agent_task_v2_stream,
                group="projection-kill",
                client=h.redis,
            )
            await queue.connect()
            assert await h.outbox.relay_once(
                queue_for_stream=lambda stream: queue if stream == queue.stream else None
            ) == 1
            process = context.Process(
                target=worker_waiting_after_application_commit,
                args=(h.settings.model_dump(mode="json"), config.model_dump(mode="json"),
                    h.prefix, h.prefix + ":official-graph-sse", "complete"),
            )

            async with httpx.AsyncClient(timeout=httpx.Timeout(20)) as client:
                disconnect_count = sum(
                    record.message == "session_sse_disconnected"
                    and getattr(record, "session_id", None) == h.session_id
                    for record in caplog.records
                )
                reader_task = asyncio.create_task(receive_until(client, "assistant.stream.delta"))
                await asyncio.wait_for(connected.wait(), 5)
                process.start()
                assert await asyncio.wait_for(asyncio.to_thread(first_chunk_sent.wait, 30), 35), \
                    f"Local model did not emit a first chunk; Worker exit={process.exitcode}"
                first_events = await asyncio.wait_for(reader_task, 15)
                marker = first_events[-1]
                assert marker["type"] == "assistant.stream.delta"
                assert marker["payload"]["delta"] == "fixture "

                async def wait_for_disconnect():
                    while sum(
                        record.message == "session_sse_disconnected"
                        and getattr(record, "session_id", None) == h.session_id
                        for record in caplog.records
                    ) <= disconnect_count:
                        await asyncio.sleep(0.01)

                await asyncio.wait_for(wait_for_disconnect(), 5)
                running = await h.tasks.get(original.id)
                assert running.status == "running"
                assert process.is_alive(), "The official graph Worker must continue after its SSE reader disconnects"
                assert not release_provider.is_set()
                if control_action == "disconnect":
                    release_provider.set()
                    await asyncio.to_thread(process.join, 60)
                    assert process.exitcode == 0, f"Official graph Worker exit={process.exitcode}"
                    completed = await h.tasks.get(original.id)
                    assert completed.status == "completed"
                    assert completed.worker_id == "projection-killed"
                    assert len(requests) == 1 and requests[0]["body"]["stream"] is True
                    assert h.runtime.calls == [], "The official graph must execute only in the child Worker"

                    resumed_events = await asyncio.wait_for(
                        receive_until(client, "turn.completed", headers={"Last-Event-ID": marker["id"]}),
                        10,
                    )
                else:
                    from tests.test_runtime_binding_persistence import (
                        make_binding,
                        make_command,
                        make_message,
                        make_payload,
                    )
                    from src.runtime.store import ContinuationLeaseLostError
                    from src.runtime.postgres_runtime_owner import runtime_owner_table
                    from src.schemas.session import ExecutionEvent
                    from src.schemas.runtime_binding import RuntimeExecutionOwner

                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT owner_epoch,owner_token,task_id,attempt_id,worker_id "
                            f"FROM {runtime_owner_table(h.settings)} WHERE binding_id=%s",
                            (h.binding.binding_id,),
                        )
                        active_owner_row = cur.fetchone()
                    active_owner = RuntimeExecutionOwner(
                        binding=h.binding,
                        owner_epoch=active_owner_row["owner_epoch"],
                        owner_token=active_owner_row["owner_token"],
                        task_id=active_owner_row["task_id"],
                        attempt_id=active_owner_row["attempt_id"],
                        worker_id=active_owner_row["worker_id"],
                    )

                    active_stop_probe = ExecutionEvent(
                        type="runtime.interrupt_applied",
                        session_id=h.session_id,
                        timestamp=datetime.now(UTC),
                        turn_id=h.binding.turn_id,
                        payload={"turn_id": h.binding.turn_id, "harness": "deepagents",
                            "cause": "interrupt", "resumable": False},
                    )
                    with pytest.raises(ContinuationLeaseLostError):
                        await h.store.append_framework_runner_stop_receipt(
                            h.session_id, active_stop_probe, runtime_owner=active_owner,
                        )
                    assert not [item for item in await h.store.list_events(h.session_id)
                        if item.type == "runtime.interrupt_applied"]

                    later_turn_id = f"turn-after-interrupt-{uuid4().hex}"
                    later_binding = make_binding(
                        h.session_id,
                        later_turn_id,
                        model_config_fingerprint=h.binding.model_config_fingerprint,
                    )
                    later_payload = make_payload().model_copy(update={
                        "content": "later input queued during interrupted turn",
                        "submit_mode": "queued",
                    })
                    later_message = make_message(h, later_binding).model_copy(update={
                        "content": later_payload.content,
                        "metadata": {
                            "turn_id": later_turn_id,
                            "delivery_status": "queued",
                            "context_eligible": False,
                        },
                    })
                    later_task = await h.tasks.submit_v2(
                        make_command(h, later_binding),
                        later_payload,
                        later_message,
                        idempotency_key=later_payload.metadata["client_message_id"],
                        model_budget=h.budget,
                    )
                    later_task_state = await h.tasks.get(later_task.id)
                    assert later_task_state.status == "queued" and later_task_state.turn_id == later_turn_id
                    interrupted_response = await client.post(
                        f"http://127.0.0.1:{port}/sessions/{h.session_id}/interrupt",
                        json={"source": "test", "reason": "stop official graph stream"},
                    )
                    assert interrupted_response.status_code == 200, interrupted_response.text
                    assert interrupted_response.json()["control_state"] == "interrupted"
                    interrupt_events = await asyncio.wait_for(
                        receive_until(client, "runtime.interrupt_requested",
                            headers={"Last-Event-ID": marker["id"]}),
                        10,
                    )
                    interrupt_types = [item["type"] for item in interrupt_events]
                    assert interrupt_types == [
                        "input.queued", "agent_task.interrupted", "runtime.interrupt_requested",
                    ]
                    assert interrupt_events[0]["payload"]["queue_entry_id"] == later_task.id
                    assert interrupt_events[0]["payload"]["queued_turn_id"] == later_turn_id
                    assert interrupt_events[-1]["payload"]["owner_revoked"] is True
                    assert interrupt_events[-1]["payload"]["automatic_resume"] is False
                    assert await asyncio.to_thread(provider_connection_closed.wait, 5), (
                        "The SDK HTTP response connection must close while the provider is still withholding its body"
                    )
                    assert not release_provider.is_set(), "The provider response must remain withheld during cancellation"
                    await asyncio.to_thread(process.join, 30)
                    assert process.exitcode == 0, f"Interrupted official graph Worker exit={process.exitcode}"
                    assert not release_provider.is_set(), \
                        "Worker cancellation must stop the blocked SDK stream without releasing the fake provider"
                    interrupted = await h.tasks.get(original.id)
                    assert interrupted.status == "interrupted"
                    assert await h.tasks.interrupt_requested(original.id)
                    assert await h.tasks.get(later_task.id) == later_task_state
                    assert (await h.tasks.get(later_task.id)).status == "queued"
                    assert len(requests) == 1 and requests[0]["body"]["stream"] is True
                    assert h.runtime.calls == [], "The official graph must execute only in the child Worker"
                    model_ledger = await h.calls.snapshot(h.binding)
                    assert len(model_ledger.calls) == 1
                    assert model_ledger.calls[0].phase == "unknown"
                    assert model_ledger.calls[0].outcome_code == "execution_interrupted"
                    assert model_ledger.calls[0].settled_at is not None
                    assert model_ledger.calls[0].usage is None
                    assert model_ledger.reserved_calls == 1
                    assert model_ledger.unknown_calls == 1
                    from langgraph.checkpoint.base import empty_checkpoint
                    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider

                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT owner_epoch,owner_token,task_id,attempt_id,worker_id "
                            f"FROM {runtime_owner_table(h.settings)} WHERE binding_id=%s",
                            (h.binding.binding_id,),
                        )
                        saved_owner = cur.fetchone()
                    old_owner = RuntimeExecutionOwner(
                        binding=h.binding,
                        owner_epoch=saved_owner["owner_epoch"],
                        owner_token=saved_owner["owner_token"],
                        task_id=saved_owner["task_id"],
                        attempt_id=saved_owner["attempt_id"],
                        worker_id=saved_owner["worker_id"],
                    )

                    stale_checkpoint_config = {"configurable": {
                        "thread_id": h.binding.thread_id,
                        "checkpoint_ns": h.binding.checkpoint_namespace,
                    }}
                    checkpoint_provider = DeepAgentCheckpointProvider(h.settings)
                    try:
                        async with checkpoint_provider.open(owner=old_owner) as stale_saver:
                            with pytest.raises(ContinuationLeaseLostError):
                                await stale_saver.aput(
                                    stale_checkpoint_config, empty_checkpoint(), {}, {},
                                )
                            with pytest.raises(ContinuationLeaseLostError):
                                await stale_saver.aput_writes(
                                    stale_checkpoint_config, [("result", "late old owner write")], "late-turn",
                                )
                    finally:
                        await checkpoint_provider.close()
                    assert await h.tasks.get(later_task.id) == later_task_state

                    with pytest.raises(ContinuationLeaseLostError):
                        await h.calls.complete(
                            old_owner, model_ledger.calls[0].intent.attempt_id, usage=None,
                        )
                    after_late_response = await h.calls.snapshot(h.binding)
                    assert after_late_response.calls[0] == model_ledger.calls[0]
                    assert after_late_response.unknown_calls == 1
                    repeated_interrupt = await client.post(
                        f"http://127.0.0.1:{port}/sessions/{h.session_id}/interrupt",
                        json={"source": "test", "reason": "duplicate stop official graph stream"},
                    )
                    assert repeated_interrupt.status_code == 200, repeated_interrupt.text
                    assert repeated_interrupt.json()["control_state"] == "interrupted"
                    repeated_ledger = await h.calls.snapshot(h.binding)
                    assert repeated_ledger.calls[0] == model_ledger.calls[0]
                    assert repeated_ledger.unknown_calls == 1

                    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities

                    h.dispatcher.set_framework_capabilities(
                        FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True)
                    )
                    interrupted_task = await h.tasks.get(original.id)
                    later_task_state = await h.tasks.get(later_task.id)
                    interrupted_stage = await h.tasks.get_framework_message_stage(
                        original.id, session_id=h.session_id,
                    )
                    interrupted_tasks = await h.tasks.list_session(h.session_id)
                    interrupted_events = await h.store.list_events(h.session_id)
                    interrupted_session = await h.store.get_session(h.session_id)
                    interrupted_ledger = await h.calls.snapshot(h.binding)
                    checkpoint_rows = {}
                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                            cur.execute(
                                f"SELECT * FROM {h.settings.deep_agents.checkpoint_schema}.{table} "
                                "WHERE thread_id=%s AND checkpoint_ns=%s",
                                (h.binding.thread_id, h.binding.checkpoint_namespace),
                            )
                            checkpoint_rows[table] = sorted(
                                cur.fetchall(), key=lambda row: repr(dict(row)),
                            )
                    assert checkpoint_rows["checkpoints"], (
                        "The official graph must persist its checkpoint before interruption"
                    )
                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table} "
                            f"WHERE event_key=%s",
                            (f"agent_turn:{original.id}",),
                        )
                        duplicate_envelope = cur.fetchone()["payload"]
                    duplicate_message_id = await queue.enqueue(duplicate_envelope)
                    redelivery_worker = RedisTaskWorker(
                        queue,
                        consumer="interrupted-redelivery",
                        handler=lambda item: h.dispatcher.handle_v2(
                            item, worker_id="interrupted-redelivery",
                        ),
                        block_ms=0,
                    )
                    assert await redelivery_worker.run_once() == 1
                    assert all(
                        pending["message_id"] != duplicate_message_id
                        for pending in await queue.pending()
                    ), "The duplicate v2 Redis delivery must be ACKed after terminal-state reconciliation"
                    assert await h.tasks.get(original.id) == interrupted_task
                    assert await h.tasks.get(later_task.id) == later_task_state
                    assert (await h.tasks.get(later_task.id)).status == "queued"
                    assert await h.tasks.get_framework_message_stage(
                        original.id, session_id=h.session_id,
                    ) == interrupted_stage
                    assert await h.tasks.list_session(h.session_id) == interrupted_tasks
                    assert await h.store.list_events(h.session_id) == interrupted_events
                    assert await h.store.get_session(h.session_id) == interrupted_session
                    assert await h.calls.snapshot(h.binding) == interrupted_ledger
                    current_checkpoint_rows = {}
                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                            cur.execute(
                                f"SELECT * FROM {h.settings.deep_agents.checkpoint_schema}.{table} "
                                "WHERE thread_id=%s AND checkpoint_ns=%s",
                                (h.binding.thread_id, h.binding.checkpoint_namespace),
                            )
                            current_checkpoint_rows[table] = sorted(
                                cur.fetchall(), key=lambda row: repr(dict(row)),
                            )
                    assert current_checkpoint_rows == checkpoint_rows
                    assert await h.tasks.get(later_task.id) == later_task_state
                    assert h.runtime.calls == [], "Redelivery must not execute the graph in the parent process"

                    assert await h.outbox.relay_once(
                        queue_for_stream=lambda stream: queue if stream == queue.stream else None
                    ) == 1, "The committed later Turn must reach the v2 Worker through the existing outbox"
                    release_provider.set()
                    provider_connection_closed.clear()
                    later_process = context.Process(
                        target=worker_waiting_after_application_commit,
                        args=(h.settings.model_dump(mode="json"), config.model_dump(mode="json"),
                            h.prefix, h.prefix + ":later-turn-after-interrupt", "complete"),
                    )
                    later_process.start()
                    await asyncio.to_thread(later_process.join, 60)
                    assert later_process.exitcode == 0, (
                        f"The queued later Turn Worker exited with {later_process.exitcode}"
                    )

                    completed_later = await h.tasks.get(later_task.id)
                    assert completed_later.status == "completed"
                    assert completed_later.turn_id == later_turn_id
                    assert completed_later.attempt_no == 1
                    assert completed_later.worker_id == "projection-killed"
                    assert len(requests) == 2, "The queued later Turn must make exactly one official SDK request"
                    assert any(
                        item["role"] == "user"
                        and item["content"] == "later input queued during interrupted turn"
                        for item in requests[1]["body"]["messages"]
                    )
                    later_ledger = await h.calls.snapshot(later_binding)
                    assert len(later_ledger.calls) == 1
                    assert later_ledger.calls[0].phase == "completed"
                    assert later_ledger.reserved_calls == 1
                    assert later_ledger.unknown_calls == 0
                    assert await h.calls.snapshot(h.binding) == interrupted_ledger
                    completed_session = await h.store.get_session(h.session_id)
                    assert sum(
                        message.content == "later input queued during interrupted turn"
                        for message in completed_session.messages
                    ) == 1
                    assert completed_session.messages[-1].content == "fixture answer"
                    completed_events = await h.store.list_events(h.session_id)
                    later_turn_events = [event for event in completed_events if event.turn_id == later_turn_id]
                    assert sum(event.type == "turn.started" for event in later_turn_events) == 1
                    assert sum(event.type == "turn.completed" for event in later_turn_events) == 1

                    def checkpoint_rows_for(binding):
                        rows = {}
                        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                            for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                                cur.execute(
                                    f"SELECT * FROM {h.settings.deep_agents.checkpoint_schema}.{table} "
                                    "WHERE thread_id=%s AND checkpoint_ns=%s",
                                    (binding.thread_id, binding.checkpoint_namespace),
                                )
                                rows[table] = sorted(
                                    cur.fetchall(), key=lambda row: repr(dict(row)),
                                )
                        return rows

                    later_checkpoint_rows = checkpoint_rows_for(later_binding)
                    assert later_checkpoint_rows["checkpoints"]
                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table} "
                            "WHERE event_key=%s",
                            (f"agent_turn:{later_task.id}",),
                        )
                        later_envelope = cur.fetchone()["payload"]
                    later_duplicate_id = await queue.enqueue(later_envelope)
                    later_redelivery_worker = RedisTaskWorker(
                        queue,
                        consumer="later-turn-redelivery-after-completion",
                        handler=lambda item: h.dispatcher.handle_v2(
                            item, worker_id="later-turn-redelivery-after-completion",
                        ),
                        block_ms=0,
                    )
                    assert await later_redelivery_worker.run_once() == 1
                    assert all(
                        pending["message_id"] != later_duplicate_id
                        for pending in await queue.pending()
                    )
                    assert await h.tasks.get(later_task.id) == completed_later
                    assert await h.store.get_session(h.session_id) == completed_session
                    assert await h.store.list_events(h.session_id) == completed_events
                    assert await h.calls.snapshot(later_binding) == later_ledger
                    assert checkpoint_rows_for(later_binding) == later_checkpoint_rows
                    assert len(requests) == 2

                    post_completion_duplicate_id = await queue.enqueue(duplicate_envelope)
                    post_completion_redelivery = RedisTaskWorker(
                        queue,
                        consumer="interrupted-redelivery-after-later-turn",
                        handler=lambda item: h.dispatcher.handle_v2(
                            item, worker_id="interrupted-redelivery-after-later-turn",
                        ),
                        block_ms=0,
                    )
                    assert await post_completion_redelivery.run_once() == 1
                    assert all(
                        pending["message_id"] != post_completion_duplicate_id
                        for pending in await queue.pending()
                    )
                    assert await h.tasks.get(original.id) == interrupted_task
                    assert await h.tasks.get(later_task.id) == completed_later
                    assert await h.store.get_session(h.session_id) == completed_session
                    assert await h.store.list_events(h.session_id) == completed_events
                    assert await h.calls.snapshot(h.binding) == interrupted_ledger
                    assert await h.calls.snapshot(later_binding) == later_ledger
                    assert checkpoint_rows_for(h.binding) == checkpoint_rows
                    assert checkpoint_rows_for(later_binding) == later_checkpoint_rows

        if control_action == "disconnect":
            resumed_types = [item["type"] for item in resumed_events]
            assert "assistant.stream.delta" in resumed_types
            assert resumed_types[-1] == "turn.completed"
            assert all(item["id"] != marker["id"] for item in resumed_events)
        persisted = await h.store.list_events(h.session_id)
        deltas = [item.payload["delta"] for item in persisted
            if item.type == "assistant.stream.delta" and item.turn_id == h.binding.turn_id]
        assert sum(item.id == marker["id"] for item in persisted) == 1
        if control_action == "interrupt":
            assert sum(item.type == "runtime.interrupt_requested" for item in persisted) == 1
            stop_receipts = [item for item in persisted if item.turn_id == h.binding.turn_id
                and item.type == "runtime.interrupt_applied"]
            assert len(stop_receipts) == 1, "Persist one runner stop receipt after the durable interrupt request"
            assert stop_receipts[0].payload["cause"] == "interrupt"
            assert stop_receipts[0].payload["resumable"] is False
            assert stop_receipts[0].attempt_id == interrupted_task.attempt_id
            assert stop_receipts[0].worker_id == interrupted_task.worker_id
            foreign_session_id = f"foreign-{h.session_id}"
            foreign_session_receipt = stop_receipts[0].model_copy(update={"session_id": foreign_session_id})
            with pytest.raises(ContinuationLeaseLostError):
                await h.store.append_framework_runner_stop_receipt(
                    foreign_session_id, foreign_session_receipt, runtime_owner=old_owner,
                )
            request_index = next(i for i, item in enumerate(persisted) if item.type == "runtime.interrupt_requested")
            assert request_index < persisted.index(stop_receipts[0])
            interrupted_snapshot_events = [item for item in persisted
                if item.type == "snapshot.saved" and item.payload.get("turn_id") == h.binding.turn_id]
            assert len(interrupted_snapshot_events) == 1, "Persist the original interrupted snapshot receipt"
            interrupted_terminal_events = [item for item in persisted
                if item.type == "turn.interrupted" and item.payload.get("turn_id") == h.binding.turn_id]
            assert len(interrupted_terminal_events) == 1, (
                "Persist the original interrupted Turn terminal event after the Runner stop receipt"
            )
            assert persisted.index(stop_receipts[0]) < persisted.index(interrupted_terminal_events[0])
            interrupted_snapshots = [item for item in await h.store.list_snapshots(h.session_id)
                if item.stage == "interrupted" and item.graph_state.get("turn_id") == h.binding.turn_id]
            assert len(interrupted_snapshots) == 1, "Persist the original interrupted runtime snapshot"
            persisted_by_id = {item.id: item for item in persisted}
            interrupted_graph_events = [
                persisted_by_id[str(item["id"])]
                for item in interrupted_snapshots[0].graph_state["event_log"]
            ]
            replayed_snapshot, replayed_terminal_events = await h.store.finalize_framework_interrupted_turn(
                h.session_id,
                interrupted_snapshots[0],
                interrupted_graph_events,
                runtime_owner=old_owner,
            )
            assert replayed_snapshot == interrupted_snapshots[0]
            assert [item.id for item in replayed_terminal_events] == [
                item.id for item in (*interrupted_snapshot_events, *interrupted_terminal_events)
            ]
            assert len([item for item in await h.store.list_events(h.session_id)
                if item.type == "turn.interrupted" and item.payload.get("turn_id") == h.binding.turn_id]) == 1
            reused_stop_receipt = await h.store.append_framework_runner_stop_receipt(
                h.session_id, stop_receipts[0], runtime_owner=old_owner,
            )
            assert reused_stop_receipt.id == stop_receipts[0].id
            conflicting_stop_receipt = stop_receipts[0].model_copy(update={
                "payload": {**stop_receipts[0].payload, "replay_conflict": True},
            })
            with pytest.raises(ContinuationLeaseLostError):
                await h.store.append_framework_runner_stop_receipt(
                    h.session_id, conflicting_stop_receipt, runtime_owner=old_owner,
                )
            assert next(item for item in await h.store.list_events(h.session_id)
                if item.id == stop_receipts[0].id) == stop_receipts[0]
            forged_owner = old_owner.model_copy(update={"owner_epoch": old_owner.owner_epoch + 1})
            forged_receipt = stop_receipts[0].model_copy(update={"id": f"forged-{uuid4().hex}"})
            with pytest.raises(ContinuationLeaseLostError):
                await h.store.append_framework_runner_stop_receipt(
                    h.session_id, forged_receipt, runtime_owner=forged_owner,
                )
            assert sum(item.type == "runtime.interrupt_applied"
                for item in await h.store.list_events(h.session_id)) == 1
        session = await h.store.get_session(h.session_id)
        if control_action == "disconnect":
            assert deltas == ["fixture ", "answer"]
            assert any(item.type == "turn.completed" for item in persisted)
            assert session.messages[-1].content == "fixture answer"
        else:
            assert deltas == ["fixture "]
            assert not any(item.type == "turn.completed" and item.turn_id == h.binding.turn_id
                for item in persisted)
            assert (interrupted_session.status.value
                == interrupted_session.metadata["control"]["control_state"] == "interrupted")
            assert not any(
                message.role.value == "assistant"
                and message.content == "fixture answer"
                and message.metadata.get("turn_id") == h.binding.turn_id
                for message in session.messages
            )
            assert session.messages[-1].content == "fixture answer"
            release_provider.set()
            assert await asyncio.to_thread(provider_body_finished.wait, 5)
    finally:
        release_provider.set()
        if reader_task is not None:
            if not reader_task.done():
                reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)
        if process is not None and process.pid is not None and process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 10)
        if later_process is not None and later_process.pid is not None and later_process.is_alive():
            later_process.terminate()
            await asyncio.to_thread(later_process.join, 10)
        server.should_exit = True
        await asyncio.wait_for(serving, 5)
        listener.close()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {h.settings.deep_agents.checkpoint_schema} CASCADE")


@pytest.mark.asyncio
async def test_separate_worker_process_executes_persisted_resume(harness):
    h = harness
    snapshot = await prepare_resumable_session(h)
    receipt = await h.dispatcher.submit_resume(
        h.session_id,
        ResumeSessionRequest(
            reason="cross-process resume",
            client_request_id="resume-separate-worker",
        ),
    )
    assert await h.outbox.relay_once(h.queue) == 1
    process = multiprocessing.get_context("spawn").Process(
        target=worker_process,
        args=(h.settings, h.prefix),
    )
    try:
        process.start()
        await asyncio.to_thread(process.join, 15)
        assert process.exitcode == 0
        result = await h.tasks.get(receipt.task.id)
        assert result.status == "completed"
        assert result.operation == "manual_resume"
        assert result.reference_id == snapshot.id
        assert result.worker_id == "separate-worker"
        session = await h.store.get_session(h.session_id)
        assert session.messages[-1].content == "worker-resume-result"
        assert h.runtime.resume_calls == []
    finally:
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 5)


@pytest.mark.asyncio
async def test_separate_worker_process_executes_persisted_approval(harness):
    h = harness
    approval = await prepare_pending_approval(h)
    receipt = await h.dispatcher.submit_approval(
        h.session_id,
        approval.id,
        ApprovalDecisionRequest(
            decision=ToolApprovalStatus.approved,
            reason="cross-process approval",
            client_request_id="approval-separate-worker",
        ),
    )
    assert await h.outbox.relay_once(h.queue) == 1
    process = multiprocessing.get_context("spawn").Process(
        target=worker_process,
        args=(h.settings, h.prefix),
    )
    try:
        process.start()
        await asyncio.to_thread(process.join, 15)
        assert process.exitcode == 0
        result = await h.tasks.get(receipt.task.id)
        assert result.status == "completed"
        assert result.operation == "approval_resume"
        assert result.reference_id == approval.id
        assert result.worker_id == "separate-worker"
        session = await h.store.get_session(h.session_id)
        assert session.messages[-1].content == "worker-approval-result"
        assert h.runtime.approval_calls == []
    finally:
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 5)


@pytest.mark.asyncio
async def test_killed_worker_pending_is_reclaimed_without_replaying_started_agent(harness):
    h = harness
    receipt = await h.dispatcher.submit(h.session_id, payload())
    assert await h.outbox.relay_once(h.queue) == 1
    context = multiprocessing.get_context("spawn")
    entered = context.Event()
    process = context.Process(target=worker_process, args=(h.settings, h.prefix, entered))
    try:
        process.start()
        assert await asyncio.to_thread(entered.wait, 15)
        running = await h.tasks.get(receipt.task.id)
        assert running.status == "running"
        process.terminate()
        await asyncio.to_thread(process.join, 5)
        assert process.exitcode is not None
        assert await h.store.renew_turn_execution(h.session_id, running.lease_token, 0)
        recovery = RedisTaskWorker(h.queue, consumer="recovery-worker", reclaim_idle_ms=1,
            handler=lambda task: h.dispatcher.handle(task, worker_id="recovery-worker"), block_ms=0)
        assert await recovery.run_once() == 1
        result = await h.tasks.get(receipt.task.id)
        assert result.status == "recovery_required" and result.attempt_no == 1
        assert h.runtime.calls == []
        assert (await h.redis.xpending(h.queue.stream, h.queue.group))["pending"] == 0
        assert (await h.store.get_session(h.session_id)).status == SessionStatus.interrupted
    finally:
        if process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 5)
