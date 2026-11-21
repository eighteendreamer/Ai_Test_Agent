"""Actual HTTP -> original service/start/prepare/admission, no business execution.

Real isolated PostgreSQL/Redis, release verifier and shared preparation;
model/config/retrieval/planning/object ports keep their explicit fixture doubles.
Private port assignment lets red tests reach the existing route itself.
"""
import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest
import pytest_asyncio

from src.api.routes.run_management import router
from src.api.routes.sessions import router as session_router
from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.application.test_runs.execution_service import TestRunExecutionService as ExecutionService
from src.application.test_runs.plan_run_service import CasePlanRunService
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.agent_task import AgentTaskAccepted
from src.schemas.case_planning import CasePlanRunRequest
from src.schemas.session import ChatMessage, CreateSessionRequest
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest
from tests.test_controlled_case_initial_submission import initial, service as initial_service
from tests.test_framework_release_binding import current_source_release


@pytest_asyncio.fixture
async def http_initial(initial):
    h = initial
    s = h.s
    parent = await s.h.sessions.create_internal_session(CreateSessionRequest(project_id=s.detail.run.project_id,
        mode_key=s.detail.run.mode_key, preferred_model="primary", metadata={"environment": "testing",
            "resource_scope": {}, "security_authorization": {}, "parent_only": "must-not-be-donated"}))
    assert await s.h.store.update_status_and_append_messages_and_events(parent.id, status=None,
        messages=[ChatMessage(id=str(uuid4()), role="user", content="PARENT_HISTORY_MUST_NOT_BECOME_FORMAL_INPUT",
            created_at=datetime.now(timezone.utc))], events=[])
    creator = CasePlanRunService(run_store=s.d.runs, suite_store=s.d.suites, plan_store=s.d.plans,
        case_service=s.env.cases, project_service=s.env.projects, session_store=s.h.store)
    detail = await creator.create(s.detail.run.project_id, s.plan.id, CasePlanRunRequest(
        creation_key="initial-http-" + uuid4().hex, mode_key=s.detail.run.mode_key, session_id=parent.id))
    item, attempt = (await s.d.runs.claim_items(run_id=detail.run.id, worker_id="initial-http-worker",
        limit=1, lease_seconds=120, now=datetime.now(timezone.utc)))[0]
    s = SimpleNamespace(**{**vars(s), "item": item, "attempt": attempt,
        "detail": await s.d.runs.get_run(detail.run.id)})
    h.s = s
    submission = initial_service(h)
    s.h.settings.deep_agents.new_turns_enabled = True
    dispatcher = AgentTaskDispatcher(s.h.settings, s.h.tasks, s.h.sessions, s.h.resources,
        framework_capabilities=h.capabilities)
    dispatcher._controlled_case_submission = submission
    execution = ExecutionService(run_service=h.kwargs["run_service"], test_case_service=s.env.cases,
        adapter=None, session_store=s.h.store, lease_heartbeat_interval_seconds=.05)
    execution._controlled_case_initial_dispatcher = dispatcher
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.include_router(session_router, prefix="/api/v1")
    app.state.test_run_execution_service, app.state.session_service = execution, s.h.sessions
    return SimpleNamespace(h=h, s=s, parent=parent, submission=submission, dispatcher=dispatcher,
        execution=execution, app=app, path=f"/api/v1/run-items/{item.id}/execute", body={"lease_token": item.lease_token})


def counts(p):
    with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
        values = {}
        for name, table, clause in (("tasks", p.s.h.tasks._tasks, "run_item_id=%s"),
            ("results", p.s.d.runs._result_table, "run_item_id=%s"),
            ("sessions", p.s.h.settings.database.postgres_session_table, "metadata->>'run_item_id'=%s")):
            cur.execute(f"SELECT count(*) AS n FROM {table} WHERE {clause}", (p.s.item.id,))
            values[name] = cur.fetchone()["n"]
        return values


async def entered_or_completed(pending, entered):
    waiting = asyncio.create_task(entered.wait())
    try:
        done, _ = await asyncio.wait({pending, waiting}, timeout=20, return_when=asyncio.FIRST_COMPLETED)
        if pending in done:
            response = await pending
            pytest.fail(f"HTTP completed before the intended preparation barrier: {response.status_code} {response.text}")
        assert entered.is_set(), "HTTP did not reach the original material loader"
    finally:
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)


class Loader:
    def __init__(self, original, call):
        self.mode_keys, self._call = original.mode_keys, call
    async def __call__(self, *args):
        return await self._call(*args)


@pytest.mark.asyncio
async def test_configured_graph_input_rule_is_frozen_in_the_original_formal_http_receipt(http_initial, monkeypatch):
    from src.application.orchestration.framework_submission_service import FrameworkReleaseSubmissionLoader
    from src.core.config import DeepAgentsConfig

    p = http_initial
    original = p.submission._loader
    config = DeepAgentsConfig(enabled=True, checkpoint_enabled=True, new_turns_enabled=False,
        pilot_mode_keys=list(original.mode_keys), release_store=original.release_store,
        release_reference=original.release_store / "reference.json",
        controlled_case_submission_policy={"checkpoint_namespace": original.checkpoint_namespace,
            "max_calls": original.max_calls, "max_tokens": original.max_tokens,
            "deadline_seconds": original.deadline_seconds, "graph_input_reservation_version": 2})
    p.submission._loader = FrameworkReleaseSubmissionLoader.from_configuration(config, p.h.capabilities,
        agent_registry=original.agent_registry, model_registry=original.model_registry, runtime_kind="langgraph")
    assert not config.new_turns_enabled and not config.controlled_case_execution_enabled
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        first = await client.post(p.path, json=p.body)
        assert first.status_code == 202, first.text
        accepted = AgentTaskAccepted.model_validate(first.json())
        budget = (await p.s.calls.snapshot(accepted.task.runtime_binding)).policy
        assert budget.schema_version == 3 and budget.graph_input_reservation_version == 2
        assert (budget.max_calls, budget.max_tokens) == (original.max_calls, original.max_tokens)
        assert budget.root_configuration(accepted.task.runtime_binding.model_config_fingerprint).key == "primary"
        assert counts(p) == dict(tasks=1, results=0, sessions=1)
        async def forbidden(*args, **kwargs):
            pytest.fail("The original receipt must precede current model or budget selection")
        p.submission._loader = replace(p.submission._loader, graph_input_reservation_version=1)
        monkeypatch.setattr(p.submission, "_prepare_and_submit", forbidden)
        before = database_digest(p.s)
        again = await client.post(p.path, json=p.body)
        assert again.status_code == 202 and again.json()["task"] == first.json()["task"]
        assert database_digest(p.s) == before
    assert (await p.s.calls.snapshot(accepted.task.runtime_binding)).policy == budget
    assert p.s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_initial_http_returns_original_202_and_retry_precedes_current_material_and_start(http_initial, monkeypatch):
    p = http_initial
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        first = await client.post(p.path, json=p.body)
        assert first.status_code == 202, first.text
        accepted = AgentTaskAccepted.model_validate(first.json())
        assert accepted.task.operation == "case_execute" and accepted.task.attempt_no == 0 and accepted.task.status == "queued"
        assert "input" not in first.json()["task"] and "lease_token" not in first.json()["task"]
        child = await p.s.h.store.get_session(accepted.task.session_id)
        parent = await p.s.h.store.get_session(p.parent.id)
        assert child.id != parent.id and child.messages == [] and child.snapshot_count == 0
        assert child.preferred_model == "primary" and "parent_only" not in child.metadata
        assert {key: child.metadata[key] for key in ("environment", "resource_scope", "security_authorization")} == {
            "environment": "testing", "resource_scope": {}, "security_authorization": {}}
        assert parent.messages[0].content == "PARENT_HISTORY_MUST_NOT_BECOME_FORMAL_INPUT"
        with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT input_payload FROM {p.s.h.tasks._tasks} WHERE id=%s", (accepted.task.id,))
            raw = cur.fetchone()["input_payload"]["case_execution_input"]
        assert raw["schema_version"] == 4 and "PARENT_HISTORY_MUST_NOT_BECOME_FORMAL_INPUT" not in str(raw)
        await p.s.d.runs.cancel_run(p.s.item.run_id, "isolated cancel after formal admission", datetime.now(timezone.utc))
        p.s.h.settings.deep_agents.new_turns_enabled = False
        p.dispatcher.set_framework_capabilities(replace(p.h.capabilities, controlled_case_available=False))
        async def forbidden(*args, **kwargs):
            pytest.fail("A committed initial retry cannot start, load current cases or prepare another Session")
        monkeypatch.setattr(p.h.kwargs["run_service"], "start_item", forbidden)
        monkeypatch.setattr(p.h.kwargs["test_case_service"], "get_version", forbidden)
        monkeypatch.setattr(p.h.kwargs["session_service"], "_new_session_record", forbidden)
        before = database_digest(p.s)
        again = await client.post(p.path, json=p.body)
        assert again.status_code == 202 and again.json()["task"] == first.json()["task"]
        assert database_digest(p.s) == before and counts(p) == dict(tasks=1, results=0, sessions=1)
    assert p.s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_initial_material_failure_is_not_a_business_result_and_can_retry_the_original_start(http_initial):
    p = http_initial
    original = p.submission._loader
    async def unavailable(*args):
        raise ValueError("private-current-material-detail")
    p.submission._loader = Loader(original, unavailable)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        failed = await client.post(p.path, json=p.body)
        assert failed.status_code == 409 and failed.json()["detail"] == "Controlled case initial preparation failed"
        assert "private-current-material-detail" not in failed.text
        running = await p.s.d.runs.get_item(p.s.item.id)
        attempt = await p.s.d.runs.get_latest_attempt(p.s.item.id)
        assert running.status == "running" and attempt.id == p.s.attempt.id and attempt.checkpoint_version == 0
        assert counts(p) == dict(tasks=0, results=0, sessions=0)
        p.submission._loader = original
        accepted = await client.post(p.path, json=p.body)
        assert accepted.status_code == 202, accepted.text
        assert (await p.s.d.runs.get_item(p.s.item.id)).started_at == running.started_at
        assert counts(p) == dict(tasks=1, results=0, sessions=1)


@pytest.mark.asyncio
async def test_capabilities_are_captured_once_before_the_first_original_receipt_await(http_initial, monkeypatch):
    p = http_initial
    entered, release = asyncio.Event(), asyncio.Event()
    original = getattr(p.submission, "find_receipt", p.submission._admission.find_receipt)
    first = True
    async def hold(*args, **kwargs):
        nonlocal first
        if first:
            first = False
            entered.set()
            await release.wait()
        return await original(*args, **kwargs)
    monkeypatch.setattr(p.submission, "find_receipt", hold, raising=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        pending = asyncio.create_task(client.post(p.path, json=p.body))
        try:
            await entered_or_completed(pending, entered)
            p.dispatcher.set_framework_capabilities(replace(p.h.capabilities, controlled_case_available=False))
            release.set()
            response = await pending
            assert response.status_code == 202, response.text
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    assert counts(p) == dict(tasks=1, results=0, sessions=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["capability", "writer"])
async def test_missing_initial_writer_returns_503_before_start_or_material(http_initial, missing):
    p = http_initial
    p.dispatcher._framework_capabilities = None if missing == "capability" else replace(p.h.capabilities, controlled_case_available=False)
    before = database_digest(p.s)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        response = await client.post(p.path, json=p.body)
    assert response.status_code == 503 and response.json()["detail"] == "framework_case_execution_unavailable"
    assert database_digest(p.s) == before and counts(p) == dict(tasks=0, results=0, sessions=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("controlled_case_input_max_version", 3), ("controlled_case_checkpoint_max_version", 0),
    ("model_budget_max_version", 1)])
async def test_old_initial_readers_leave_no_fake_result_task_or_child_session(http_initial, field, value):
    p = http_initial
    p.dispatcher.set_framework_capabilities(replace(p.h.capabilities, **{field: value}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        response = await client.post(p.path, json=p.body)
    assert response.status_code == 503 and "unavailable" in response.json()["detail"]
    assert counts(p) == dict(tasks=0, results=0, sessions=0) and p.s.h.runtime.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["material", "sql", "budget"])
async def test_disabling_initial_route_during_preparation_or_inside_sql_cannot_commit_a_candidate(http_initial, monkeypatch, boundary):
    p = http_initial
    if boundary == "material":
        original = p.submission._loader
        async def disable(*args):
            value = await original(*args)
            p.s.h.settings.deep_agents.new_turns_enabled = False
            return value
        p.submission._loader = Loader(original, disable)
    elif boundary == "sql":
        original = p.submission._admission._submit_sync
        def disable(*args, **kwargs):
            p.s.h.settings.deep_agents.new_turns_enabled = False
            return original(*args, **kwargs)
        monkeypatch.setattr(p.submission._admission, "_submit_sync", disable)
    else:
        from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
        original = PostgresFrameworkModelCalls.freeze_submission
        def disable(self, *args, **kwargs):
            value = original(self, *args, **kwargs)
            p.s.h.settings.deep_agents.new_turns_enabled = False
            return value
        monkeypatch.setattr(PostgresFrameworkModelCalls, "freeze_submission", disable)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        response = await client.post(p.path, json=p.body)
    assert response.status_code == 503 and response.json()["detail"] == "framework_case_initial_admission_disabled"
    assert counts(p) == dict(tasks=0, results=0, sessions=0) and p.s.h.runtime.calls == []
    from tests.test_framework_model_admission import counts as model_admission_counts
    originals = model_admission_counts(SimpleNamespace(settings=p.s.h.settings, calls=p.s.calls))
    assert {key: originals[key] for key in ("tasks", "owners", "outbox", "budgets")} == {
        "tasks": 0, "owners": 0, "outbox": 0, "budgets": 0}


@pytest.mark.asyncio
async def test_three_concurrent_http_candidates_return_one_original_without_orphan_sessions(http_initial):
    p = http_initial
    original, entered, drafts = p.submission._loader, asyncio.Event(), []
    async def together(session, request, command):
        drafts.append(session.id)
        if len(drafts) == 3:
            entered.set()
        await asyncio.wait_for(entered.wait(), timeout=20)
        return await original(session, request, command)
    p.submission._loader = Loader(original, together)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        responses = await asyncio.gather(*(client.post(p.path, json=p.body) for _ in range(3)))
    assert [response.status_code for response in responses] == [202, 202, 202], [response.text for response in responses]
    assert len(drafts) == 3 and len({response.json()["task"]["id"] for response in responses}) == 1
    assert counts(p) == dict(tasks=1, results=0, sessions=1) and p.s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_material_preparation_uses_the_existing_lease_watch_and_never_completes_an_error_result(http_initial, monkeypatch):
    p = http_initial
    original, entered, release = p.submission._loader, asyncio.Event(), asyncio.Event()
    async def hold(*args):
        entered.set()
        await release.wait()
        return await original(*args)
    p.submission._loader = Loader(original, hold)
    async def lost(*args, **kwargs):
        raise RuntimeError("isolated initial lease heartbeat loss")
    monkeypatch.setattr(p.h.kwargs["run_service"], "heartbeat_item", lost)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        pending = asyncio.create_task(client.post(p.path, json=p.body))
        try:
            await entered_or_completed(pending, entered)
            response = await asyncio.wait_for(pending, timeout=10)
            assert response.status_code == 503 and "heartbeat" in response.text
        finally:
            release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
    assert counts(p) == dict(tasks=0, results=0, sessions=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["outbox", "task"])
async def test_damaged_initial_originals_never_fall_back_to_a_legacy_execution_or_repair(http_initial, drift):
    p = http_initial
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        first = await client.post(p.path, json=p.body)
        assert first.status_code == 202, first.text
        task_id = first.json()["task"]["id"]
        with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
            if drift == "outbox":
                cur.execute(f"DELETE FROM {p.s.h.settings.database.postgres_task_outbox_table} WHERE event_key=%s", ("agent_turn:" + task_id,))
            else:
                cur.execute(f"DELETE FROM {p.s.h.tasks._tasks} WHERE id=%s", (task_id,))
        before = database_digest(p.s)
        response = await client.post(p.path, json=p.body)
        assert response.status_code == 409, response.text
        assert database_digest(p.s) == before and counts(p)["results"] == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["disabled", "other_mode", "legacy_checkpoint"])
async def test_unselected_initial_route_keeps_original_start_and_never_prepares_formal_material(http_initial, monkeypatch, route):
    p = http_initial
    if route == "disabled":
        p.s.h.settings.deep_agents.new_turns_enabled = False
    elif route == "other_mode":
        p.submission._loader = replace(p.submission._loader, mode_keys=frozenset({"code_review"}))
    else:
        from src.application.test_runs.agent_case_execution import CHECKPOINT_KEY
        await p.s.d.runs.save_checkpoint(p.s.item.id, p.s.item.lease_token, CHECKPOINT_KEY,
            {"existing_legacy_intent": True}, 1, datetime.now(timezone.utc))
    async def original_start(*args, **kwargs):
        assert kwargs == {}
        raise ValueError("isolated original start marker")
    monkeypatch.setattr(p.h.kwargs["run_service"], "start_item", original_start)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        response = await client.post(p.path, json=p.body)
    assert response.status_code == 409 and response.json()["detail"] == "isolated original start marker"
    assert counts(p) == dict(tasks=0, results=0, sessions=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", ["checkpoint", "recovered"])
async def test_unknown_initial_attempt_does_not_downgrade_into_legacy_business_result(http_initial, state):
    p = http_initial
    if state == "checkpoint":
        await p.s.d.runs.save_checkpoint(p.s.item.id, p.s.item.lease_token, "unknown-initial-execution",
            {"unknown_effect": True}, 1, datetime.now(timezone.utc))
    else:
        with postgres_connect(p.s.h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {p.s.d.runs._attempt_table} SET record=jsonb_set(record,"
                "'{recovered_from_attempt_id}',to_jsonb(%s::text)) WHERE id=%s", (str(uuid4()), p.s.attempt.id))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=p.app), base_url="http://initial") as client:
        response = await client.post(p.path, json=p.body)
    assert response.status_code == 409, response.text
    assert response.json()["detail"] == "Controlled case initial preparation failed"
    assert counts(p) == dict(tasks=0, results=0, sessions=0) and p.s.h.runtime.calls == []


def test_initial_execute_openapi_advertises_existing_receipts_and_202():
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    responses = app.openapi()["paths"]["/api/v1/run-items/{item_id}/execute"]["post"]["responses"]
    assert responses["202"]["content"]["application/json"]["schema"]["$ref"].endswith("/AgentTaskAccepted")
    schema = responses["200"]["content"]["application/json"]["schema"]
    assert {entry["$ref"].split("/")[-1] for entry in schema["anyOf"]} == {
        "RunItemApprovalPending", "TestCaseResultRecord", "AgentTaskAccepted"}
