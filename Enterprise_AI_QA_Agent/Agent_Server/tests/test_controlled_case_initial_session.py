"""Real initial Session/Task admission and original-only receipt lookup.

Uses real isolated PostgreSQL/Redis. Frozen planning/configuration/object
fixtures remain doubles; no graph, model, target or new Worker is invoked.
"""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_agent_task_store import AgentSubmissionConflict
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.session import ChatMessage, SessionStatus
from src.schemas.runtime_binding import RuntimeExecutionOwner
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import (
    formal_case, pg_domain, prepare_domain, database_digest, reread_command, implementation,
)


def admission(s):
    return implementation().ControlledCaseAdmission(run_store=s.d.runs, case_store=s.d.cases, task_store=s.h.tasks)


async def candidate(s, *, existing=False):
    session = deepcopy(await s.h.store.get_session(s.session.id))
    session.id = s.session.id if existing else str(uuid4())
    session.event_count, session.snapshot_count, session.state_revision = 0, 0, 0
    raw = s.command.model_dump(mode="json")
    raw.update(task_id=str(uuid4()), session_id=session.id)
    binding = raw["case_execution_input"]["graph_input"]["binding"]
    binding.update(session_id=session.id, binding_id=str(uuid4()))
    return session, reread_command(raw)


async def submit(s, session, command, **changes):
    values = dict(lease_token=s.item.lease_token, model_budget=s.budget, new_session=session)
    values.update(changes)
    return await admission(s).submit(command, **values)


def capabilities(s):
    # These readers do not enable case execution or any formal writer.
    return FrameworkWorkerCapabilities(s.binding.dependency_lock_sha256, True)


@pytest.mark.asyncio
async def test_new_session_and_all_initial_facts_commit_in_the_original_admission(formal_case):
    s = formal_case
    draft, command = await candidate(s)
    original = deepcopy(draft)
    assert await s.h.store.get_session(draft.id) is None
    receipt = await submit(s, draft, command)
    saved = await s.h.store.get_session(draft.id)
    assert saved.id == command.session_id and saved.project_id == s.detail.run.project_id
    assert saved.status == SessionStatus.idle and saved.messages == [] and saved.snapshot_count == 0
    assert draft == original and draft.state_revision == 0
    events = await s.h.store.list_events(draft.id)
    assert [event.type for event in events] == ["session.created", "test_run.case_admitted"]
    assert receipt.id == command.task_id and receipt.status == "queued" and receipt.attempt_no == 0
    assert (await s.calls.snapshot(command.runtime_binding)).policy == s.budget
    assert await s.h.store.get_session(s.session.id) is not None
    with postgres_connect(s.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {s.h.tasks._attempts}")
        assert cur.fetchone()["n"] == 0
        cur.execute(f"SELECT count(*) AS n FROM {s.h.settings.database.postgres_message_table}")
        assert cur.fetchone()["n"] == 0
    assert s.h.runtime.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["session", "budget", "attempt", "event"])
async def test_each_initial_write_boundary_rolls_back_the_new_session_and_all_original_facts(formal_case, monkeypatch, failure):
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

    s = formal_case
    draft, command = await candidate(s)
    target, method = {"session": (s.h.store, "create_session_in_transaction"),
        "budget": (PostgresFrameworkModelCalls, "freeze_submission"),
        "attempt": (s.d.runs, "_write_attempt"), "event": (s.h.tasks, "_event")}[failure]
    original = getattr(target, method)
    def fail(*args, **kwargs):
        original(*args, **kwargs)
        raise RuntimeError("isolated failure after initial write")
    monkeypatch.setattr(target, method, fail)
    before = database_digest(s)
    with pytest.raises(RuntimeError, match="after initial write"):
        await submit(s, draft, command)
    assert database_digest(s) == before and await s.h.store.get_session(draft.id) is None
    assert draft.state_revision == 0 and s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_new_session_intent_never_adopts_or_overwrites_an_existing_session(formal_case):
    s = formal_case
    draft, command = await candidate(s, existing=True)
    draft.title = "Must not overwrite the stored title"
    before = database_digest(s)
    with pytest.raises(AgentSubmissionConflict):
        await submit(s, draft, command)
    assert database_digest(s) == before and s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_new_session_values_are_captured_before_the_thread_await(formal_case, monkeypatch):
    s = formal_case
    draft, command = await candidate(s)
    expected = deepcopy(draft)
    entered, release = asyncio.Event(), asyncio.Event()
    original = asyncio.to_thread
    async def hold(function, *args, **kwargs):
        if getattr(function, "__name__", "") == "_submit_sync":
            entered.set()
            await release.wait()
        return await original(function, *args, **kwargs)
    monkeypatch.setattr(asyncio, "to_thread", hold)
    pending = asyncio.create_task(submit(s, draft, command))
    waiting = asyncio.create_task(entered.wait())
    try:
        # The old API raises before reaching the thread; preserve that red
        # result rather than hiding it behind a barrier timeout.
        done, _ = await asyncio.wait({pending, waiting},
            timeout=10, return_when=asyncio.FIRST_COMPLETED)
        if pending in done:
            await pending
        assert entered.is_set()
        draft.title = "Changed caller title"
        draft.metadata["run_item_id"] = "changed-caller-item"
        release.set()
        await pending
    finally:
        release.set()
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        await asyncio.gather(pending, return_exceptions=True)
    saved = await s.h.store.get_session(expected.id)
    assert saved.title == expected.title and saved.metadata == expected.metadata
    assert draft.state_revision == 0 and s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_racing_initial_sessions_leave_one_original_and_no_orphan_sessions(formal_case):
    s = formal_case
    candidates = [await candidate(s) for _ in range(6)]
    receipts = await asyncio.gather(*(submit(s, draft, command) for draft, command in candidates), return_exceptions=True)
    assert sum(isinstance(value, AgentSubmissionConflict) for value in receipts) == 5
    committed = [value for value in receipts if not isinstance(value, Exception)]
    assert len(committed) == 1 and committed[0].status == "queued"
    with postgres_connect(s.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT id FROM {s.h.settings.database.postgres_session_table} WHERE id=ANY(%s)",
            ([draft.id for draft, _ in candidates],))
        assert [row["id"] for row in cur.fetchall()] == [committed[0].session_id]
        for table in (s.h.tasks._tasks, s.calls.budgets_table, s.h.settings.database.postgres_task_outbox_table):
            cur.execute(f"SELECT count(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 1
    assert s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_unadmitted_receipt_lookup_is_read_only_and_returns_none(formal_case):
    s = formal_case
    before = database_digest(s)
    assert await admission(s).find_receipt(s.item.id, lease_token=s.item.lease_token, capabilities=capabilities(s)) is None
    assert database_digest(s) == before


@pytest.mark.asyncio
async def test_lost_initial_reply_is_recovered_without_new_session_configuration_or_execution(formal_case, monkeypatch):
    s = formal_case
    draft, command = await candidate(s)
    service = admission(s)
    real = service._submit_sync
    def lose_reply(*args, **kwargs):
        real(*args, **kwargs)
        raise RuntimeError("isolated lost reply after actual commit")
    with monkeypatch.context() as scoped:
        scoped.setattr(service, "_submit_sync", lose_reply)
        with pytest.raises(RuntimeError, match="after actual commit"):
            await service.submit(command, lease_token=s.item.lease_token, model_budget=s.budget, new_session=draft)
    await s.d.runs.cancel_run(s.item.run_id, "isolated cancel after admission", datetime.now(timezone.utc))
    before = database_digest(s)
    def forbidden(*args, **kwargs):
        raise AssertionError("Original receipt lookup cannot create, budget, claim or execute")
    with monkeypatch.context() as scoped:
        scoped.setattr(s.h.store, "create_session_in_transaction", forbidden)
        scoped.setattr(s.d.runs, "_write_attempt", forbidden)
        scoped.setattr(RuntimeExecutionOwner, "__init__", forbidden)
        for name in ("claim_controlled_case", "begin", "finish"):
            scoped.setattr(s.h.tasks, name, forbidden)
        receipt = await service.find_receipt(s.item.id, lease_token=s.item.lease_token, capabilities=capabilities(s))
    assert receipt.id == command.task_id and receipt.session_id == draft.id and receipt.attempt_no == 0
    assert database_digest(s) == before and s.h.runtime.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["outbox", "task", "budget", "checkpoint", "input"])
async def test_receipt_lookup_requires_all_originals_and_never_repairs_them(formal_case, drift):
    s = formal_case
    draft, command = await candidate(s)
    await submit(s, draft, command)
    with postgres_connect(s.h.settings) as conn, conn.cursor() as cur:
        if drift == "outbox":
            cur.execute(f"DELETE FROM {s.h.settings.database.postgres_task_outbox_table} WHERE event_key=%s", ("agent_turn:"+command.task_id,))
        elif drift == "task":
            cur.execute(f"DELETE FROM {s.h.tasks._tasks} WHERE id=%s", (command.task_id,))
        elif drift == "budget":
            cur.execute(f"UPDATE {s.calls.budgets_table} SET policy=jsonb_set(policy,'{{max_calls}}','999') WHERE binding_id=%s", (command.runtime_binding.binding_id,))
        elif drift == "checkpoint":
            cur.execute(f"UPDATE {s.d.runs._attempt_table} SET record=jsonb_set(record,'{{checkpoint_payload,submission_sha256}}',%s::jsonb) WHERE id=%s",
                ('"'+'0'*64+'"', s.attempt.id))
        else:
            cur.execute(f"UPDATE {s.h.tasks._tasks} SET input_payload='{{}}' WHERE id=%s", (command.task_id,))
    before = database_digest(s)
    with pytest.raises(AgentSubmissionConflict):
        await admission(s).find_receipt(s.item.id, lease_token=s.item.lease_token, capabilities=capabilities(s))
    assert database_digest(s) == before and s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_original_only_lookup_cannot_recreate_a_receipt_after_its_candidate_read(formal_case, monkeypatch):
    s = formal_case
    draft, command = await candidate(s)
    await submit(s, draft, command)
    real = asyncio.to_thread
    changed = []
    async def remove(function, *args, **kwargs):
        value = await real(function, *args, **kwargs)
        if getattr(function, "__name__", "") == "_read_receipt_candidate":
            with postgres_connect(s.h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"DELETE FROM {s.h.tasks._tasks} WHERE id=%s", (command.task_id,))
                cur.execute(f"UPDATE {s.d.runs._attempt_table} SET record=record || %s::jsonb WHERE id=%s",
                    ('{"checkpoint_version":0,"checkpoint_key":null,"checkpoint_payload":{},"checkpoint_at":null}', s.attempt.id))
            changed.append(database_digest(s))
        return value
    monkeypatch.setattr(asyncio, "to_thread", remove)
    with pytest.raises(AgentSubmissionConflict, match="Original admission receipt disappeared; lookup cannot admit work"):
        await admission(s).find_receipt(s.item.id, lease_token=s.item.lease_token, capabilities=capabilities(s))
    assert len(changed) == 1 and database_digest(s) == changed[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["artifact", "checkpoint", "capability", "lease"])
async def test_receipt_lookup_keeps_artifact_format_and_original_lease_rejections(formal_case, unavailable):
    from dataclasses import replace

    s = formal_case
    draft, command = await candidate(s)
    await submit(s, draft, command)
    caps, token = capabilities(s), s.item.lease_token
    assert not caps.controlled_case_available and not caps.controlled_case_settlement_available
    if unavailable == "artifact":
        caps = replace(caps, dependency_lock_sha256="b"*64)
    elif unavailable == "checkpoint":
        caps = replace(caps, controlled_case_checkpoint_max_version=0)
    elif unavailable == "capability":
        caps = None
    else:
        token = "foreign-lease"
    before = database_digest(s)
    with pytest.raises(AgentSubmissionConflict if unavailable == "lease" else TaskDeferred):
        await admission(s).find_receipt(s.item.id, lease_token=token, capabilities=caps)
    assert database_digest(s) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["history", "project", "mode", "metadata", "active", "pending"])
async def test_invalid_initial_session_never_publishes_any_partial_admission(formal_case, invalid):
    s = formal_case
    draft, command = await candidate(s)
    if invalid == "history":
        draft.messages = [ChatMessage(id="invented", role="user", content="not a formal row", created_at=datetime.now(timezone.utc))]
    elif invalid == "project":
        draft.project_id = None
    elif invalid == "mode":
        draft.mode_key = "default"
    elif invalid == "metadata":
        draft.metadata["run_item_id"] = "foreign-item"
    elif invalid == "active":
        draft.status = SessionStatus.running
    else:
        draft.metadata["pending_turn"] = {"turn_id": "foreign-turn"}
    before = database_digest(s)
    with pytest.raises(ValueError):
        await submit(s, draft, command)
    assert database_digest(s) == before and await s.h.store.get_session(draft.id) is None
