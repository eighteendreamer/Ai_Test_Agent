"""Original startup records survive preparation failure without a second start.

Actual PG/Redis and in-memory implementations are distinguished. Preparation
uses real release/context ports with controlled external material sources.
"""
from datetime import datetime, timedelta, timezone

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.run_management import RunItemLeaseRequest
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest, submit as admit
from tests.test_controlled_case_initial_submission import initial, service, submit
from tests.test_controlled_case_task_input import source as memory_case
from tests.test_framework_release_binding import current_source_release


@pytest.mark.asyncio
async def test_actual_material_failure_can_retry_from_the_original_pg_start_without_reset(initial):
    h = initial
    async def unavailable(*args):
        raise ValueError("isolated initial material unavailability")
    before = database_digest(h.s)
    with pytest.raises(ValueError, match="^Controlled case initial preparation failed$"):
        await submit(h, service(h, submission_loader=unavailable))
    assert database_digest(h.s) == before
    original = await h.s.d.runs.get_latest_attempt(h.s.item.id)
    replay = await h.kwargs["run_service"].start_item(h.s.item.id,
        RunItemLeaseRequest(lease_token=h.s.item.lease_token), formal_initial=True)
    assert replay == h.s.item and database_digest(h.s) == before
    assert await h.s.d.runs.get_latest_attempt(h.s.item.id) == original
    task = await submit(h)
    assert task.operation == "case_execute" and task.status == "queued" and task.attempt_no == 0
    assert (await h.s.d.runs.get_latest_attempt(h.s.item.id)).id == original.id
    assert h.s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_pg_start_replay_is_read_only_and_six_concurrent_readers_keep_all_original_times(formal_case):
    import asyncio

    s = formal_case
    before = database_digest(s)
    originals = await s.d.runs.get_latest_attempt(s.item.id)
    values = await asyncio.gather(*(s.d.runs.start_item(s.item.id, s.item.lease_token,
        datetime.now(timezone.utc), formal_initial=True) for _ in range(6)))
    assert values == [s.item] * 6 and database_digest(s) == before
    assert await s.d.runs.get_latest_attempt(s.item.id) == originals


@pytest.mark.asyncio
async def test_memory_start_replay_retains_the_original_attempt_times_and_no_new_claim(memory_case):
    s = memory_case
    before = await s.store.get_run(s.item.run_id)
    item = await s.store.start_item(s.item.id, s.item.lease_token, s.now + timedelta(seconds=1), formal_initial=True)
    assert item == s.item and await s.store.get_run(s.item.run_id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["lease", "expired", "checkpoint", "start_time", "claim_pin"])
async def test_pg_start_replay_cannot_promote_missing_or_foreign_original_facts(formal_case, invalid):
    s = formal_case
    token, now = s.item.lease_token, datetime.now(timezone.utc)
    if invalid == "lease":
        token = "foreign-original-token"
    elif invalid == "expired":
        now = s.item.lease_expires_at + timedelta(seconds=1)
    elif invalid == "checkpoint":
        await s.d.runs.save_checkpoint(s.item.id, token, "legacy-original-execution", {"started": True}, 1, now)
    else:
        field = "started_at" if invalid == "start_time" else "plan_snapshot_identity"
        with postgres_connect(s.h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {s.d.runs._attempt_table} SET record=jsonb_set(record,%s,'null') WHERE id=%s",
                ([field], s.attempt.id))
    before = database_digest(s)
    with pytest.raises(ValueError):
        await s.d.runs.start_item(s.item.id, token, now, formal_initial=True)
    assert database_digest(s) == before and s.h.runtime.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["lease", "expired", "checkpoint", "start_time", "claim_pin"])
async def test_memory_start_replay_has_the_same_original_fact_refusals(memory_case, invalid):
    s = memory_case
    token, now = s.item.lease_token, s.now + timedelta(seconds=1)
    if invalid == "lease":
        token = "foreign-original-token"
    elif invalid == "expired":
        now = s.item.lease_expires_at + timedelta(seconds=1)
    elif invalid == "checkpoint":
        await s.store.save_checkpoint(s.item.id, token, "legacy-original-execution", {"started": True}, 1, now)
    else:
        field = "started_at" if invalid == "start_time" else "plan_snapshot_identity"
        attempt = await s.store.get_latest_attempt(s.item.id)
        s.store._attempts[attempt.id] = attempt.model_copy(update={field: None})
    before = await s.store.get_run(s.item.run_id)
    with pytest.raises(ValueError):
        await s.store.start_item(s.item.id, token, now, formal_initial=True)
    assert await s.store.get_run(s.item.run_id) == before


@pytest.mark.asyncio
async def test_generic_start_cannot_read_a_retained_formal_reservation_as_initial_start_authority(formal_case):
    s = formal_case
    await admit(s)
    before = database_digest(s)
    with pytest.raises(ValueError):
        await s.d.runs.start_item(s.item.id, s.item.lease_token, datetime.now(timezone.utc), formal_initial=True)
    assert database_digest(s) == before and s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_fixed_target_selection_cannot_use_no_environment_start_evidence(memory_case):
    from uuid import uuid4
    from src.application.test_runs.plan_mapping import json_digest
    from src.application.test_runs.run_store import _unadmitted_start_receipt
    from src.schemas.business_planning import BusinessEnvironmentSelection

    s = memory_case
    run = s.detail.run.model_copy(deep=True)
    run.plan_snapshot.plan.request.environment = BusinessEnvironmentSelection(environment_id=str(uuid4()),
        snapshot_id=str(uuid4()), expected_snapshot_sha256="a" * 64)
    attempt = s.attempt.model_copy(deep=True)
    attempt.plan_snapshot_identity.sha256 = json_digest(run.plan_snapshot.model_dump(mode="json"))
    assert not _unadmitted_start_receipt(run, s.item, attempt)


@pytest.mark.asyncio
async def test_inherited_execution_cannot_use_an_initial_start_receipt(memory_case):
    from uuid import uuid4
    from src.application.test_runs.run_store import _unadmitted_start_receipt

    s = memory_case
    attempt = s.attempt.model_copy(update={"recovered_from_attempt_id": str(uuid4())})
    assert not _unadmitted_start_receipt(s.detail.run, s.item, attempt)


@pytest.mark.asyncio
async def test_unscoped_pg_start_keeps_the_original_legacy_running_refusal(formal_case):
    s = formal_case
    before = database_digest(s)
    with pytest.raises(ValueError, match="Illegal run item transition from running"):
        await s.d.runs.start_item(s.item.id, s.item.lease_token, datetime.now(timezone.utc))
    assert database_digest(s) == before


@pytest.mark.asyncio
async def test_unscoped_memory_start_keeps_the_original_legacy_running_refusal(memory_case):
    s = memory_case
    before = await s.store.get_run(s.item.run_id)
    with pytest.raises(ValueError, match="Illegal run item transition from running"):
        await s.store.start_item(s.item.id, s.item.lease_token, s.now + timedelta(seconds=1))
    assert await s.store.get_run(s.item.run_id) == before


@pytest.mark.asyncio
async def test_public_start_cannot_request_the_internal_formal_scope(initial):
    import httpx
    from fastapi import FastAPI
    from src.api.routes.run_management import router

    h = initial
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.test_run_service = h.kwargs["run_service"]
    before = database_digest(h.s)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://start") as client:
        path = f"/api/v1/run-items/{h.s.item.id}/start"
        response = await client.post(path, json={"lease_token": h.s.item.lease_token, "formal_initial": True})
        assert response.status_code == 422
        ordinary = await client.post(path, json={"lease_token": h.s.item.lease_token})
        assert ordinary.status_code == 409 and "Illegal run item transition from running" in ordinary.text
    assert database_digest(h.s) == before
