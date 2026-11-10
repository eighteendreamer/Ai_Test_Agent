"""Actual HTTP -> ExecutionService -> original formal decision transaction.

Fixed official graph/local HTTP and real PostgreSQL/Redis; no provider or
domain target. Private port assignment allows the pre-implementation red
case to reach the existing HTTP route rather than fail fixture construction.
"""
import asyncio
from dataclasses import replace
import json
import logging

from fastapi import FastAPI
import httpx
import pytest

from src.api.routes.run_management import router
from src.api.routes.sessions import router as session_router
from src.application.test_runs.execution_service import TestRunExecutionService as ExecutionService
from src.application.test_runs.run_service import TestRunService as RunService
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.agent_task import AgentTaskAccepted
from src.schemas.run_management import RunItemApprovalPending
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_dispatch import compose, dispatch_caps
from tests.test_controlled_case_approval_submission import implementation as submissions
from tests.test_controlled_case_approval_state import park_state
from tests.test_controlled_case_approval_wait import facts
from tests.test_controlled_case_approval_runtime import owned, ports


def application(p, *, caps=None):
    dispatcher, runtime = compose(p, caps=caps)
    dispatcher._controlled_case_approval_submission = submissions(p)
    runs = RunService(store=p.s.d.runs, project_service=None, suite_service=None, test_case_service=None)
    service = ExecutionService(run_service=runs, test_case_service=None, adapter=None,
        session_store=p.s.h.store, tool_job_service=p.bridge.jobs)
    service._controlled_case_approval_dispatcher = dispatcher
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.include_router(session_router, prefix="/api/v1")
    app.state.test_run_execution_service = service
    app.state.session_service = p.s.h.sessions
    return app, dispatcher, service


def path(p):
    return f"/api/v1/run-items/{p.s.item.id}/approval"


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_http_decision_and_exact_retry_keep_the_original_task_and_native_state(pending_formal, decision):
    p = pending_formal
    wait = await park_state(p)
    original = await p.s.h.tasks.get(p.h.task.id), native_originals(p), await p.s.d.runs.get_run(p.s.item.run_id)
    app, _, _ = application(p)
    payload = dict(approval_id=wait.batch[0].approval_id, decision=decision, reason="Original HTTP decision")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
        first = await client.post(path(p), json=payload)
        assert first.status_code == 202, first.text
        accepted = AgentTaskAccepted.model_validate(first.json())
        saved = facts(p)
        again = await client.post(path(p), json={**payload, "reason": "Changed retry note", "client_request_id": "retry"})
        assert again.status_code == 202 and again.json()["task"] == first.json()["task"]
        assert facts(p) == saved
        opposite = await client.post(path(p), json={**payload, "decision": "denied" if decision == "approved" else "approved"})
        assert opposite.status_code == 409 and facts(p) == saved
    task = accepted.task
    assert task.operation == "case_approval" and task.parent_task_id == p.h.task.id
    assert (task.run_id, task.run_item_id, task.project_id) == (p.s.item.run_id, p.s.item.id, p.s.detail.run.project_id)
    assert task.status == "queued" and task.attempt_no == 0 and task.attempt_id is None
    assert task.runtime_binding == p.s.binding and task.reference_id == payload["approval_id"]
    assert "input" not in first.json()["task"] and "lease_token" not in first.json()["task"]
    assert original == (await p.s.h.tasks.get(p.h.task.id), native_originals(p), await p.s.d.runs.get_run(p.s.item.run_id))
    assert len(p.requests) == 1 and p.effects == []
    progress = next(entry for entry in accepted.session.framework_approval_progress if entry.approval_id == task.reference_id)
    assert progress.phase == "decision_submitted" and progress.decision == decision
    assert progress.delivery_state == "queued" and progress.tool_status.value == "waiting_approval"


@pytest.mark.asyncio
@pytest.mark.parametrize("other", ["approved", "denied"])
async def test_concurrent_http_decisions_share_one_original_admission(pending_formal, other):
    p = pending_formal
    wait = await park_state(p)
    app, _, _ = application(p)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
        responses = await asyncio.gather(*(client.post(path(p), json=dict(
            approval_id=wait.batch[0].approval_id, decision=decision)) for decision in ("approved", other)))
    assert sorted(r.status_code for r in responses) == ([202, 202] if other == "approved" else [202, 409])
    accepted = [r.json()["task"] for r in responses if r.status_code == 202]
    assert len({task["id"] for task in accepted}) == 1
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS n FROM {p.s.h.tasks._tasks} WHERE run_item_id=%s AND operation='case_approval'", (p.s.item.id,))
        assert cur.fetchone()["n"] == 1
    assert len(p.requests) == 1 and p.effects == []


@pytest.mark.asyncio
async def test_formal_http_routes_missing_source_to_original_integrity_refusal(pending_formal, monkeypatch):
    p = pending_formal
    wait = await park_state(p)
    approval_id = wait.batch[0].approval_id
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {p.h.settings.database.postgres_approval_table} SET metadata=metadata-'source' WHERE id=%s", (approval_id,))
    app, _, service = application(p)
    async def forbidden(*args, **kwargs):
        raise AssertionError("A retained formal original cannot fall back to the legacy Agent adapter")
    monkeypatch.setattr(service, "_resolve_agent_approval", forbidden)
    saved = facts(p)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
        response = await client.post(path(p), json=dict(approval_id=approval_id, decision="approved"))
    assert response.status_code == 409 and "original complete batch identity changed" in response.text
    assert facts(p) == saved and len(p.requests) == 1 and p.effects == []


@pytest.mark.asyncio
async def test_unreserved_item_with_installed_formal_port_still_uses_its_original_legacy_handler(formal_case, monkeypatch):
    from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
    from src.application.runtime.tool_job_service import ToolJobService
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore
    from src.runtime.framework_approval_projection import FrameworkApprovalProjection
    from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
    from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
    from src.schemas.run_management import RunItemApprovalDecisionRequest

    s = formal_case
    jobs = ToolJobService(PostgresToolJobStore(s.h.settings))
    projection = FrameworkApprovalProjection(s.h.settings, sessions=s.h.store, jobs=jobs)
    submission = ControlledCaseApprovalSubmission(ControlledCaseApprovalWaits(s.h.tasks, projection=projection))
    dispatcher = AgentTaskDispatcher(s.h.settings, s.h.tasks, s.h.sessions, s.h.resources,
        framework_capabilities=dispatch_caps(), controlled_case_approval_submission=submission)
    runs = RunService(store=s.d.runs, project_service=None, suite_service=None, test_case_service=None)
    service = ExecutionService(run_service=runs, test_case_service=None, adapter=None, session_store=s.h.store, tool_job_service=jobs)
    service.set_controlled_case_approval_dispatcher(dispatcher)
    pending = RunItemApprovalPending(session_id=s.session.id, run_id=s.item.run_id, run_item_id=s.item.id,
        attempt_no=1, approval_id="legacy-approval", tool_job_id="legacy-job", summary="Legacy handler receipt")
    observed = []
    async def legacy(item, run, payload):
        observed.append((item.id, run.id, payload.approval_id))
        return pending
    monkeypatch.setattr(service, "_resolve_agent_approval", legacy)
    before = await s.d.runs.get_run(s.item.run_id)
    assert await service.resolve_item_approval(s.item.id, RunItemApprovalDecisionRequest(
        approval_id=pending.approval_id, decision="approved")) == pending
    assert observed == [(s.item.id, s.item.run_id, pending.approval_id)]
    assert await s.d.runs.get_run(s.item.run_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["missing_task", "missing_outbox", "checkpoint", "missing_reservation"])
async def test_formal_lookup_conflicts_never_fall_back_or_repair_originals(pending_formal, caplog, drift):
    p = pending_formal
    wait = await park_state(p)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if drift == "missing_task":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET operation='message' WHERE id=%s", (p.h.task.id,))
        elif drift == "missing_outbox":
            cur.execute(f"DELETE FROM {p.h.settings.database.postgres_task_outbox_table} WHERE event_key=%s", ("agent_turn:"+p.h.task.id,))
        elif drift == "checkpoint":
            cur.execute(f"UPDATE {p.s.d.runs._attempt_table} SET record=jsonb_set(record,'{{checkpoint_payload,admission,task_id}}',%s::jsonb) WHERE id=%s",
                (json.dumps("foreign-task"), p.s.attempt.id))
        else:
            cur.execute(f"UPDATE {p.s.d.runs._attempt_table} SET record=jsonb_set(record,'{{checkpoint_key}}','null') WHERE id=%s", (p.s.attempt.id,))
    app, _, _ = application(p)
    saved = facts(p)
    caplog.set_level(logging.WARNING)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
        response = await client.post(path(p), json=dict(approval_id=wait.batch[0].approval_id, decision="approved"))
    assert response.status_code == 409, response.text
    assert facts(p) == saved and len(p.requests) == 1 and p.effects == []
    assert any(entry.message == "controlled_case_approval_source_rejected" for entry in caplog.records)


@pytest.mark.asyncio
async def test_unsupported_formal_reader_returns_visible_503_without_recording_a_decision(pending_formal):
    p = pending_formal
    wait = await park_state(p)
    app, _, _ = application(p, caps=replace(dispatch_caps(), controlled_case_checkpoint_max_version=6))
    saved = facts(p)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
        response = await client.post(path(p), json=dict(approval_id=wait.batch[0].approval_id, decision="approved"))
    assert response.status_code == 503 and "framework_case_checkpoint_format_unavailable" in response.text
    assert facts(p) == saved and len(p.requests) == 1 and p.effects == []


@pytest.mark.asyncio
async def test_http_admission_keeps_one_capability_snapshot_across_original_lookup(pending_formal, monkeypatch):
    p = pending_formal
    wait = await park_state(p)
    captured = dispatch_caps()
    app, dispatcher, _ = application(p, caps=captured)
    real = asyncio.to_thread
    observed = []
    async def observe(function, *args, **kwargs):
        result = await real(function, *args, **kwargs)
        if getattr(function, "__name__", "") == "_find_item_delivery":
            observed.append(args[-1])
            dispatcher.set_framework_capabilities(replace(captured, controlled_case_checkpoint_max_version=6))
        return result
    monkeypatch.setattr(asyncio, "to_thread", observe)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
        first = await client.post(path(p), json=dict(approval_id=wait.batch[0].approval_id, decision="approved"))
        assert first.status_code == 202, first.text
        assert observed == [captured] and observed[0] is captured
        saved = facts(p)
        later = await client.post(path(p), json=dict(approval_id=wait.batch[1].approval_id, decision="approved"))
        assert later.status_code == 503 and facts(p) == saved
    assert len(p.requests) == 1 and p.effects == []


@pytest.mark.asyncio
async def test_original_outbox_removed_after_lookup_cannot_authorize_a_decision(pending_formal, monkeypatch):
    p = pending_formal
    wait = await park_state(p)
    app, _, _ = application(p)
    real = asyncio.to_thread
    after_drift = []
    async def change(function, *args, **kwargs):
        result = await real(function, *args, **kwargs)
        if getattr(function, "__name__", "") == "_find_item_delivery":
            with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"DELETE FROM {p.h.settings.database.postgres_task_outbox_table} WHERE event_key=%s", ("agent_turn:"+p.h.task.id,))
            after_drift.append(facts(p))
        return result
    monkeypatch.setattr(asyncio, "to_thread", change)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
        response = await client.post(path(p), json=dict(approval_id=wait.batch[0].approval_id, decision="approved"))
    assert response.status_code == 409, response.text
    assert len(after_drift) == 1 and facts(p) == after_drift[0]
    assert len(p.requests) == 1 and p.effects == []


@pytest.mark.asyncio
async def test_http_sibling_admission_does_not_wait_for_the_live_session_execution_lock(pending_formal, monkeypatch):
    p = pending_formal
    asset, b = await owned(p)
    runtime, executor = ports(p)
    entered, release = asyncio.Event(), asyncio.Event()
    handler = p.bridge.runtime._tool_runtime_service._handlers["inspect_source"]
    async def hold(*args, **kwargs):
        entered.set()
        await release.wait()
        return await handler(*args, **kwargs)
    monkeypatch.setitem(p.bridge.runtime._tool_runtime_service._handlers, "inspect_source", hold)
    app, _, _ = application(p)
    running = asyncio.create_task(runtime.execute(b, executor=executor, resource_id="http-live-sibling", fencing_token=2))
    try:
        await asyncio.wait_for(entered.wait(), 30)
        before = await p.s.h.tasks.get(b.id), native_originals(p), await p.s.calls.snapshot(p.s.binding)
        async with p.s.h.sessions._session_locks[p.s.binding.session_id]:
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
                response = await asyncio.wait_for(client.post(path(p), json=dict(
                    approval_id=asset.state["tool_results"][0]["approval_id"], decision="denied")), 10)
        assert response.status_code == 202, response.text
        assert before == (await p.s.h.tasks.get(b.id), native_originals(p), await p.s.calls.snapshot(p.s.binding))
        assert len(p.requests) == 1 and p.effects == []
    finally:
        release.set()
        outcome = await asyncio.wait_for(running, 30)
    assert len(outcome.graph_outcome.native_interrupts) == 1 and len(p.requests) == len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_formal_progress_reuses_the_public_get_projection_across_actual_execution(pending_formal, monkeypatch, decision):
    from tests.test_controlled_case_approval_claim import implementation as continuations, wire

    p = pending_formal
    wait = await park_state(p)
    state = await submissions(p)._waits.read_state(wire(p, p.h.task.id), capabilities=dispatch_caps())
    selected = next(entry["approval_id"] for entry in state.state["tool_results"] if entry["input"]["path"] == "b.py")
    chosen = next(entry for entry in wait.batch if entry.approval_id == selected)
    app, _, _ = application(p)
    session_path = f"/api/v1/sessions/{p.s.binding.session_id}"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
        before = facts(p)
        initial = await client.get(session_path)
        assert initial.status_code == 200, initial.text
        assert {entry["phase"] for entry in initial.json()["framework_approval_progress"]} == {"awaiting_decision"}
        assert facts(p) == before
        admitted = await client.post(path(p), json=dict(approval_id=chosen.approval_id, decision=decision))
        assert admitted.status_code == 202, admitted.text
        task = await continuations(p).claim(wire(p, admitted.json()["task"]["id"]),
            worker_id="http-progress-owner", capabilities=dispatch_caps())
        runtime, executor = ports(p)
        entered, release = asyncio.Event(), asyncio.Event()
        if decision == "approved":
            handler = p.bridge.runtime._tool_runtime_service._handlers["inspect_source"]
            async def hold(*args, **kwargs):
                entered.set()
                await release.wait()
                return await handler(*args, **kwargs)
            monkeypatch.setitem(p.bridge.runtime._tool_runtime_service._handlers, "inspect_source", hold)
        running = asyncio.create_task(runtime.execute(task, executor=executor,
            resource_id="http-public-progress", fencing_token=2))
        try:
            if decision == "approved":
                await asyncio.wait_for(entered.wait(), 30)
                response = await client.get(session_path)
                progress = next(entry for entry in response.json()["framework_approval_progress"] if entry["approval_id"] == chosen.approval_id)
                assert progress["phase"] == "executing" and progress["tool_status"] == "running"
        finally:
            release.set()
            await asyncio.wait_for(running, 30)
        before = facts(p)
        final = await client.get(session_path)
        progress = next(entry for entry in final.json()["framework_approval_progress"] if entry["approval_id"] == chosen.approval_id)
        assert progress["phase"] == "applied" and progress["decision"] == decision
        assert progress["outcome"] == ("tool_result" if decision == "approved" else "rejected")
        assert facts(p) == before and len(p.requests) == 1 and len(p.effects) == (decision == "approved")
        with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {p.h.settings.database.postgres_tool_job_table} SET output_payload='{{}}' WHERE id=%s", (chosen.tool_job_id,))
        response = await client.get(session_path)
        progress = next(entry for entry in response.json()["framework_approval_progress"] if entry["approval_id"] == chosen.approval_id)
        assert progress["phase"] == "recovery_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["source_shape", "source_hash", "decision_hash"])
async def test_formal_public_progress_reports_changed_protocol_as_recovery_without_repair(pending_formal, drift):
    p = pending_formal
    wait = await park_state(p)
    app, _, _ = application(p)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://formal") as client:
        admitted = await client.post(path(p), json=dict(approval_id=wait.batch[0].approval_id, decision="approved"))
        assert admitted.status_code == 202, admitted.text
        with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
            if drift == "source_shape":
                cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET input_payload='[]'::jsonb WHERE id=%s", (p.h.task.id,))
            elif drift == "source_hash":
                cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET input_hash=%s WHERE id=%s", ("0"*64, p.h.task.id))
            else:
                cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET input_payload=jsonb_set(input_payload,"
                    "'{controlled_case_approval_admission,admission_sha256}',%s::jsonb) WHERE id=%s",
                    (json.dumps("0"*64), admitted.json()["task"]["id"]))
        saved = facts(p)
        response = await client.get(f"/api/v1/sessions/{p.s.binding.session_id}")
    assert response.status_code == 200, response.text
    progress = next(entry for entry in response.json()["framework_approval_progress"] if entry["approval_id"] == wait.batch[0].approval_id)
    assert progress["phase"] == "recovery_required"
    assert facts(p) == saved and len(p.requests) == 1 and p.effects == []
