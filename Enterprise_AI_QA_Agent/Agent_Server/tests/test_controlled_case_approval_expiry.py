"""Observe an expired physical approval owner, then read immutable originals."""
from copy import deepcopy
from dataclasses import replace
import asyncio
from threading import Event
from types import SimpleNamespace

import pytest
import pytest_asyncio

from src.application.context.observation_runtime_service import ObservationRuntimeService
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.runtime_binding import RuntimeExecutionOwner
from src.schemas.framework_approval import approval_value_hash
from src.schemas.session import InterruptSessionRequest
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest
from tests.test_controlled_case_pending_approvals import pending_formal, native_originals
from tests.test_controlled_case_approval_assessment import approval_assessment_ready, approval_assessment, freeze, reader as assessment_reader
from tests.test_controlled_case_approval_claim import wire
from tests.test_controlled_case_approval_runtime import expire_lease
from tests.test_controlled_case_projection_parts import checkpoint, observation_services
from tests.test_controlled_case_approval_finalization import finalize


def reader(t, *, writer=False):
    return ControlledCaseResultReader(t.p.s.h.tasks, approval_continuations=t.service,
        capabilities=replace(assessment_reader(t)._capabilities,
            controlled_case_approval_expiry_observation_available=writer))


async def observe(t, *, lease="session", expire=True):
    if expire:
        with postgres_connect(t.p.h.settings) as conn, conn.cursor() as cur:
            expire_lease(t.p, cur, lease)
    return await t.service.observe_expired(wire(t.p, t.a.id), capabilities=reader(t, writer=True)._capabilities)


async def read(t, *, memory=False, port=None):
    port = reader(t) if port is None else port
    operation = (ControlledCaseSettlements(t.p.s.h.tasks).read_expired_memory if memory
        else ControlledCaseSettlements(t.p.s.h.tasks).read_expired_assessment)
    return await operation(wire(t.p, t.a.id), capabilities=port._capabilities, controlled_case_reader=port)


@pytest.mark.asyncio
async def test_expired_approval_observation_preserves_formal_attempt_and_reads_original_assessment(approval_assessment):
    t, p = approval_assessment, approval_assessment.p
    assessment = await freeze(t)
    original = deepcopy(checkpoint(p))
    parents = await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(t.b.id)
    native = native_originals(p)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        expire_lease(p, cur, "session")
    assert not await p.s.h.tasks.renew_framework_execution(t.a, p.h.settings.orchestration.turn_execution_lease_seconds)
    observed = await t.service.observe_expired(wire(p, t.a.id), capabilities=replace(reader(t)._capabilities,
        controlled_case_approval_expiry_observation_available=True))
    assert observed.status == "recovery_required" and observed.error_code == "execution_owner_expired"
    assert (observed.attempt_id, observed.attempt_no, observed.worker_id) == (t.a.attempt_id, t.a.attempt_no, t.a.worker_id)
    assert not hasattr(observed, "runtime_owner") and not hasattr(observed, "lease_token")
    assert checkpoint(p) == original and native_originals(p) == native
    assert parents == (await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(t.b.id))
    before = database_digest(p.s)
    loaded = await ControlledCaseSettlements(p.s.h.tasks).read_expired_assessment(wire(p, t.a.id),
        capabilities=reader(t)._capabilities, controlled_case_reader=reader(t))
    assert loaded == assessment and loaded.scope == "controlled_case_assessment_preparation_only"
    assert database_digest(p.s) == before and (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    assert len(p.requests) == 2 and len(p.effects) == 1


def test_expiry_observer_is_default_off_and_not_an_execution_or_settlement_writer():
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    assert not caps.controlled_case_approval_expiry_observation_available
    assert not caps.controlled_case_approval_claim_available and not caps.controlled_case_approval_settlement_available


@pytest.mark.asyncio
@pytest.mark.parametrize("lease", ["session", "owner", "formal"])
async def test_each_real_lease_loss_is_observed_once_without_renewal_or_formal_completion(approval_assessment, lease):
    from src.runtime.framework_worker_activity import ACTIVITY_KEY

    t, p = approval_assessment, approval_assessment.p
    asset = await freeze(t)
    original = checkpoint(p)
    value = await observe(t, lease=lease)
    before = database_digest(p.s)
    assert await t.service.observe_expired(wire(p, t.a.id), capabilities=reader(t)._capabilities) == value
    assert database_digest(p.s) == before and await read(t) == asset
    assert checkpoint(p) == original and (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    events = [e for e in await p.s.h.store.list_events(p.s.session.id)
        if e.type == "agent_task.recovery_required" and e.payload.get("task_id") == t.a.id]
    assert len(events) == 1 and events[0].payload["execution_returned"] is False
    assert events[0].payload[ACTIVITY_KEY]["event"]["execution_returned"] is False
    with pytest.raises(TaskDeferred):
        await t.service.claim(wire(p, t.a.id), worker_id="must-not-replay-expired", capabilities=reader(t)._capabilities)
    assert database_digest(p.s) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["disabled", "live", "foreign_session", "foreign_owner", "interrupted", "cancelled_session", "cancelled_control"])
async def test_observation_cannot_mark_a_live_foreign_or_cancelled_scope_as_expiry(approval_assessment, change):
    t, p = approval_assessment, approval_assessment.p
    caps = reader(t, writer=change != "disabled")._capabilities
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if change not in {"disabled", "live"}:
            expire_lease(p, cur, "formal")
        if change == "foreign_session":
            cur.execute(f"UPDATE {p.s.h.tasks._session_table} SET metadata=metadata || '{{\"turn_lease_token\":\"foreign\"}}'::jsonb WHERE id=%s", (p.s.session.id,))
        elif change == "foreign_owner":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks}_runtime SET owner_epoch=owner_epoch+1,task_id='foreign' WHERE binding_id=%s", (p.s.binding.binding_id,))
        elif change == "interrupted":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET interrupt_requested=TRUE WHERE id=%s", (t.a.id,))
        elif change == "cancelled_session":
            cur.execute(f"UPDATE {p.s.h.tasks._session_table} SET status='cancelled' WHERE id=%s", (p.s.session.id,))
        elif change == "cancelled_control":
            cur.execute(f"UPDATE {p.s.h.tasks._session_table} SET metadata=jsonb_set(metadata,'{{control,control_state}}','\"cancelled\"') WHERE id=%s", (p.s.session.id,))
    before = database_digest(p.s)
    with pytest.raises((RuntimeError, ValueError, TaskDeferred)):
        await t.service.observe_expired(wire(p, t.a.id), capabilities=caps)
    assert database_digest(p.s) == before and (await p.s.h.tasks.get(t.a.id)).status == "running"


@pytest.mark.asyncio
async def test_readers_do_not_observe_expiry_or_construct_execution_owners_implicitly(approval_assessment, monkeypatch):
    from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService

    t, p = approval_assessment, approval_assessment.p
    asset = await freeze(t)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        expire_lease(p, cur, "session")
    before = database_digest(p.s)
    with pytest.raises(RuntimeError, match="not an expired execution original"):
        await read(t)
    assert database_digest(p.s) == before
    await observe(t, expire=False)
    before = database_digest(p.s)
    def forbidden(*args, **kwargs):
        raise AssertionError("Expired original reads cannot acquire an owner, renew, execute or write")
    monkeypatch.setattr(RuntimeExecutionOwner, "__init__", forbidden)
    monkeypatch.setattr(AgentCaseAssessmentService, "assess_from_evidence", forbidden)
    for name in ("claim", "claim_controlled_case", "begin", "finish", "renew_framework_execution", "_update_status"):
        monkeypatch.setattr(p.s.h.tasks, name, forbidden)
    for name in ("_write_item", "_write_attempt"):
        monkeypatch.setattr(type(p.s.d.runs), name, forbidden)
    monkeypatch.setattr(p.s.h.store, "append_event_in_transaction", forbidden)
    assert await read(t) == asset and database_digest(p.s) == before
    with pytest.raises((RuntimeError, ValueError, ContinuationLeaseLostError)):
        await freeze(t)
    with pytest.raises(RuntimeError, match="settlement is missing"):
        await ControlledCaseSettlements(p.s.h.tasks).acknowledge_delivery(wire(p, t.a.id),
            capabilities=reader(t)._capabilities, controlled_case_reader=reader(t))
    assert database_digest(p.s) == before and len(p.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["task", "session", "audit", "ack_loss", "cancel_waiter"])
async def test_expiry_observation_commits_or_rolls_back_as_one_existing_task_transaction(approval_assessment, monkeypatch, failure):
    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        expire_lease(p, cur, "session")
    cls = type(t.service)
    original, update, interrupt = cls._observe_expired, p.s.h.tasks._update_status, p.s.h.tasks._interrupt_expired_session
    append = p.s.h.store.append_event_in_transaction
    entered, release, finished = Event(), Event(), Event()
    def fail_after(function):
        def write(*args, **kwargs):
            result = function(*args, **kwargs)
            raise RuntimeError("isolated expiry observation rollback")
        return write
    def audit(*args, **kwargs):
        result = append(*args, **kwargs)
        if args[2].type == "agent_task.recovery_required":
            if failure == "audit":
                raise RuntimeError("isolated expiry observation rollback")
            if failure == "cancel_waiter":
                entered.set()
                assert release.wait(60)
        return result
    def done(self, *args):
        try:
            value = original(self, *args)
            if failure == "ack_loss":
                raise RuntimeError("isolated expiry observation ACK loss")
            return value
        finally:
            finished.set()
    before = database_digest(p.s)
    with monkeypatch.context() as patch:
        patch.setattr(cls, "_observe_expired", done)
        patch.setattr(p.s.h.store, "append_event_in_transaction", audit)
        if failure == "task":
            patch.setattr(p.s.h.tasks, "_update_status", fail_after(update))
        elif failure == "session":
            patch.setattr(p.s.h.tasks, "_interrupt_expired_session", fail_after(interrupt))
        operation = asyncio.create_task(observe(t, expire=False))
        if failure == "cancel_waiter":
            try:
                assert await asyncio.to_thread(entered.wait, 60)
                operation.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await operation
            finally:
                release.set()
                assert await asyncio.to_thread(finished.wait, 60)
        else:
            with pytest.raises(RuntimeError, match="isolated expiry observation"):
                await operation
    committed = failure in {"ack_loss", "cancel_waiter"}
    assert (await p.s.h.tasks.get(t.a.id)).status == ("recovery_required" if committed else "running")
    if not committed:
        assert database_digest(p.s) == before
    await observe(t, expire=False)
    events = [e for e in await p.s.h.store.list_events(p.s.session.id)
        if e.type == "agent_task.recovery_required" and e.payload.get("task_id") == t.a.id]
    assert len(events) == 1 and (await read(t)).task_id == t.a.id
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["missing_port", "old_reader", "decision", "parent_return", "owner", "expiry_audit", "expiry_returned", "artifact", "assessment", "native"])
async def test_expired_reads_reject_missing_or_changed_originals_without_repair(approval_assessment, changed):
    from src.schemas.framework_approval import approval_value_hash

    t, p = approval_assessment, approval_assessment.p
    await freeze(t)
    await observe(t)
    port = reader(t)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if changed == "old_reader":
            port = ControlledCaseResultReader(p.s.h.tasks, approval_continuations=t.service,
                capabilities=replace(port._capabilities, controlled_case_checkpoint_max_version=11))
        elif changed == "decision":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks}_decision SET applied_at=NULL WHERE approval_id=%s", (t.a.reference_id,))
        elif changed == "parent_return":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET result_payload=NULL WHERE id=%s", (t.b.id,))
        elif changed == "owner":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks}_runtime SET owner_epoch=owner_epoch+1 WHERE binding_id=%s", (p.s.binding.binding_id,))
        elif changed == "expiry_audit":
            cur.execute(f"DELETE FROM {p.h.settings.database.postgres_event_table} WHERE type='agent_task.recovery_required' AND payload->>'task_id'=%s", (t.a.id,))
        elif changed == "expiry_returned":
            cur.execute(f"UPDATE {p.h.settings.database.postgres_event_table} SET payload=jsonb_set(payload,'{{execution_returned}}','true') "
                "WHERE type='agent_task.recovery_required' AND payload->>'task_id'=%s", (t.a.id,))
        elif changed == "artifact":
            cur.execute(f"UPDATE {p.h.settings.database.postgres_tool_artifact_table} SET content_text='foreign' WHERE tool_job_id=%s", (p.effects[0][2],))
        elif changed == "assessment":
            saved = checkpoint(p)
            raw = deepcopy(saved.checkpoint_payload)
            raw["assessment"]["completion"]["summary"] = "foreign assessment"
            raw["assessment"]["asset_sha256"] = approval_value_hash({k: v for k, v in raw["assessment"].items() if k != "asset_sha256"})
            p.s.d.runs._write_attempt(cur, saved.model_copy(update={"checkpoint_payload": raw}))
        elif changed == "native":
            cur.execute(f"UPDATE {p.h.settings.deep_agents.checkpoint_schema}.checkpoints SET metadata=jsonb_set(metadata,'{{source}}','\"update\"') WHERE checkpoint_id=%s",
                (t.outcome.graph_outcome.native_terminal.proof.checkpoint_id,))
    before = database_digest(p.s)
    with pytest.raises((RuntimeError, ValueError, TaskDeferred)):
        await ControlledCaseSettlements(p.s.h.tasks).read_expired_assessment(wire(p, t.a.id),
            capabilities=port._capabilities, controlled_case_reader=None if changed == "missing_port" else port)
    assert database_digest(p.s) == before and len(p.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_assessment_ready", [{"receipt": "false_actual"}, {"receipt": "empty_checks"}], indirect=True)
async def test_expired_original_verdict_is_not_promoted_to_pass(approval_assessment):
    t = approval_assessment
    asset = await freeze(t)
    await observe(t)
    loaded = await read(t)
    assert loaded == asset and loaded.completion.status == ("failed" if t.options["receipt"] == "false_actual" else "blocked")
    assert (await t.p.s.d.runs.get_run(t.p.s.item.run_id)).results == [] and len(t.p.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_single_schema7_origin_is_read_after_observed_expiry(approval_assessment):
    t = approval_assessment
    asset = await freeze(t)
    await observe(t)
    assert await read(t) == asset
    assert checkpoint(t.p).checkpoint_payload["approval_history"]["schema_version"] == 7


@pytest.mark.asyncio
async def test_concurrent_observation_and_expired_reads_keep_one_loss_boundary(approval_assessment):
    t, p = approval_assessment, approval_assessment.p
    asset = await freeze(t)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        expire_lease(p, cur, "session")
    a, b = await asyncio.gather(observe(t, expire=False), observe(t, expire=False))
    assert a == b
    before = database_digest(p.s)
    assert await asyncio.gather(read(t), read(t)) == [asset, asset]
    assert database_digest(p.s) == before and len(p.requests) == 2


@pytest_asyncio.fixture
async def approval_memory(approval_assessment_ready, request, monkeypatch):
    import src.runtime.framework_turn_memory_projection as memory_parts
    from tests.test_memory_embedding_runtime import _EmbeddingService

    t, options = approval_assessment_ready, getattr(request, "param", {})
    p = t.p
    t.outcome = await t.runtime.execute(t.a, executor=t.worker, resource_id="approval-memory", fencing_token=3)
    async with observation_services(p) as (store, memories, _):
        # Row-verification positives require completed embedding evidence.
        # This existing deterministic provider is an explicit fixture port,
        # not a real embedding supplier or permission for a paid call.
        embeddings = _EmbeddingService()
        memories._embedding_runtime_service = None if options.get("missing_embedding") else embeddings
        p.s.h.sessions._memory_runtime_service = memories
        p.s.h.sessions._observation_runtime_service = ObservationRuntimeService()
        record, recorded = memory_parts.record_memory_row_projection, []
        def fail(*args, **kwargs):
            result = record(*args, **kwargs)
            recorded.append(result)
            if len(recorded) == options["fail_after"]:
                raise RuntimeError("isolated approval derived Memory row rollback after application commit")
            return result
        with monkeypatch.context() as patch:
            if options.get("fail_after"):
                patch.setattr(memory_parts, "record_memory_row_projection", fail)
            response = await finalize(t)
        assert response.session.status.value == "completed"
        asset = await freeze(t)
        await observe(t)
        parts = checkpoint(p).checkpoint_payload["projection_receipts"]
        plan, execution = parts["post_commit_memory_plan"], parts["post_commit_memory_execution"]
        assert len(plan["requests"]) > 1
        if options.get("fail_after"):
            assert len(recorded) == options["fail_after"]
            assert execution["schema_version"] == 2 and execution["state"] == "running"
            assert len(execution["row_receipts"]) == options["fail_after"] - 1
            assert len(execution["embedding_receipts"]) == options["fail_after"]
            assert {item["status"] for item in execution["embedding_receipts"]} == {"completed"}
        else:
            assert execution["state"] == "completed"
        yield SimpleNamespace(t=t, p=p, store=store, memories=memories, assessment=asset, plan=plan,
            execution=execution, embeddings=embeddings)


def memory_digest(m):
    with postgres_connect(m.p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text),'[]'::jsonb) AS rows "
            f"FROM {m.p.h.settings.database.postgres_memory_table} t")
        rows = cur.fetchone()["rows"]
    return approval_value_hash({"originals": database_digest(m.p.s), "memory_rows": rows})


@pytest.mark.asyncio
async def test_expired_approval_memory_reads_real_rows_without_owner_or_any_writer(approval_memory, monkeypatch, caplog):
    m, t = approval_memory, approval_memory.t
    before = memory_digest(m)
    def forbidden(*args, **kwargs):
        raise AssertionError("Expired approval Memory reads cannot acquire an owner, rebuild, compensate or write")
    monkeypatch.setattr(RuntimeExecutionOwner, "__init__", forbidden)
    monkeypatch.setattr(m.memories, "execute_turn_memory_plan", forbidden)
    monkeypatch.setattr(m.p.s.h.sessions, "_finalize_runtime_result", forbidden)
    monkeypatch.setattr(m.store, "write", forbidden)
    for name in ("claim", "begin", "finish", "renew_framework_execution", "_update_status"):
        monkeypatch.setattr(m.p.s.h.tasks, name, forbidden)
    for name in ("_write_item", "_write_attempt"):
        monkeypatch.setattr(type(m.p.s.d.runs), name, forbidden)
    monkeypatch.setattr(m.p.s.h.store, "append_event_in_transaction", forbidden)
    caplog.set_level("INFO")
    result = await read(t, memory=True)
    ids = [item["request_id"] for item in m.plan["requests"]]
    assert result.scope == "derived_turn_memory_reconciliation_only" and result.status == "completed"
    assert result.reason_code == "all_rows_verified" and result.request_ids == ids
    observations = checkpoint(m.p).checkpoint_payload["projection_receipts"]["observation_projection_asset"]["write_requests"]
    def text(request):
        return "\n".join(part for part in (request["summary"], request["content"]) if part)
    expected_calls = ([list(map(text, observations))] if observations else []) + [
        [text(item["request"])] for item in m.plan["requests"]]
    assert approval_value_hash(m.embeddings.calls) == approval_value_hash(expected_calls)
    assert {item["status"] for item in m.execution["embedding_receipts"]} == {"completed"}
    assert result.missing_request_ids == result.unknown_request_ids == result.drifted_request_ids == []
    assert await read(t, memory=True) == result and await read(t) == m.assessment
    assert approval_value_hash(m.embeddings.calls) == approval_value_hash(expected_calls)
    assert memory_digest(m) == before and len(m.p.requests) == 2 and len(m.p.effects) == 1
    assert t.a.lease_token not in result.model_dump_json() and t.a.runtime_owner.controlled_case_lease.lease_token not in result.model_dump_json()
    assert any(record.message == "controlled_case_expired_memory_read" and record.automatic_replay is False for record in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_memory", [{"missing_embedding": True}], indirect=True)
async def test_expired_approval_missing_embedding_keeps_unavailability_without_retry(approval_memory, monkeypatch):
    m = approval_memory
    before = memory_digest(m)
    def forbidden(*args, **kwargs):
        raise AssertionError("Unavailable embedding cannot be repaired by an expired original reader")
    monkeypatch.setattr(m.memories, "execute_turn_memory_plan", forbidden)
    monkeypatch.setattr(m.store, "write", forbidden)
    result = await read(m.t, memory=True)
    ids = [item["request_id"] for item in m.plan["requests"]]
    assert result.status == "completed" and result.reason_code == "embedding_configuration_unavailable"
    assert result.request_ids == result.unavailable_embedding_request_ids == ids
    assert result.missing_request_ids == result.unknown_request_ids == result.drifted_request_ids == []
    assert {item["status"] for item in m.execution["embedding_receipts"]} == {"unavailable"}
    assert await read(m.t, memory=True) == result and memory_digest(m) == before
    assert m.embeddings.calls == [] and len(m.p.requests) == 2 and len(m.p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["missing", "content", "metadata", "embedding", "updated_at"])
async def test_expired_approval_derived_row_drift_is_reported_without_repair_or_reassessment(approval_memory, changed):
    m, p = approval_memory, approval_memory.p
    identity = m.plan["requests"][0]["request_id"]
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        table = p.h.settings.database.postgres_memory_table
        if changed == "missing":
            cur.execute(f"DELETE FROM {table} WHERE id=%s", (identity,))
        else:
            updates = {"content": "content='changed approval derived row'", "metadata": "metadata=metadata || '{\"foreign\":true}'::jsonb",
                "embedding": "embedding=CASE WHEN embedding IS NULL THEN '[1,2,3]'::vector ELSE NULL END",
                "updated_at": "updated_at=updated_at+interval '1 second'"}
            cur.execute(f"UPDATE {table} SET {updates[changed]} WHERE id=%s", (identity,))
        assert cur.rowcount == 1
    before = memory_digest(m)
    result = await read(m.t, memory=True)
    assert result.status == "drifted" and result.reason_code == "row_evidence_drifted"
    assert result.drifted_request_ids == [identity]
    assert await read(m.t) == m.assessment and await read(m.t, memory=True) == result
    assert memory_digest(m) == before and (await p.s.d.runs.get_run(p.s.item.run_id)).results == []


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_memory", [{"fail_after": 1}, {"fail_after": 2}], indirect=True)
async def test_expired_approval_real_post_commit_memory_write_failure_stays_unknown(approval_memory, monkeypatch):
    m, p = approval_memory, approval_memory.p
    events = [event for event in await p.s.h.store.list_events(p.s.session.id) if event.type == "session.post_commit_effect_failed"]
    assert len(events) == 1 and events[0].payload["effect_kind"] == "turn_memory" and events[0].payload["status"] == "unknown"
    before = memory_digest(m)
    def forbidden(*args, **kwargs):
        raise AssertionError("Unknown approval derived Memory cannot be replayed by an original reader")
    monkeypatch.setattr(m.memories, "execute_turn_memory_plan", forbidden)
    monkeypatch.setattr(p.s.h.sessions, "_finalize_runtime_result", forbidden)
    result = await read(m.t, memory=True)
    ids = [item["request_id"] for item in m.plan["requests"]]
    committed = len(m.execution["row_receipts"]) if m.execution else 0
    assert result.status == "unknown" and result.failure_observed and result.reason_code == "effect_failure_observed"
    assert result.request_ids == ids[:committed] and result.unknown_request_ids == result.missing_request_ids == ids[committed:]
    assert result.drifted_request_ids == [] and await read(m.t, memory=True) == result
    assert await read(m.t) == m.assessment and memory_digest(m) == before
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
async def test_expired_approval_required_observation_drift_is_not_treated_as_optional_derived_memory(approval_memory):
    m, p = approval_memory, approval_memory.p
    parts = checkpoint(p).checkpoint_payload["projection_receipts"]
    identity = parts["observation_projection_asset"]["observations"][0]["id"]
    assert identity not in [item["request_id"] for item in m.plan["requests"]]
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"DELETE FROM {p.h.settings.database.postgres_memory_table} WHERE id=%s", (identity,))
        assert cur.rowcount == 1
    before = memory_digest(m)
    for memory in (False, True):
        with pytest.raises(RuntimeError, match="[Oo]bservation"):
            await read(m.t, memory=memory)
    assert memory_digest(m) == before and len(p.requests) == 2


@pytest.mark.asyncio
async def test_expired_approval_memory_requires_explicit_original_reader(approval_memory):
    m = approval_memory
    before = memory_digest(m)
    with pytest.raises(RuntimeError, match="original history reader"):
        await ControlledCaseSettlements(m.p.s.h.tasks).read_expired_memory(wire(m.p, m.t.a.id),
            capabilities=reader(m.t)._capabilities)
    assert memory_digest(m) == before


@pytest.mark.asyncio
async def test_concurrent_expired_approval_memory_reads_are_only_evidence_reads(approval_memory):
    m = approval_memory
    before = memory_digest(m)
    a, b = await asyncio.gather(read(m.t, memory=True), read(m.t, memory=True))
    assert a == b and a.status == "completed" and memory_digest(m) == before
    assert (await m.p.s.d.runs.get_run(m.p.s.item.run_id)).results == [] and len(m.p.requests) == 2


@pytest.mark.asyncio
async def test_expiry_observation_preserves_session_interrupt_requested_by_real_control_api(approval_assessment_ready, caplog):
    t, p = approval_assessment_ready, approval_assessment_ready.p
    t.outcome = await t.runtime.execute(t.a, executor=t.worker, resource_id="approval-interrupt-expiry", fencing_token=3)
    await p.s.h.sessions.interrupt_session(p.s.session.id,
        InterruptSessionRequest(reason="isolated approval stop intent before lease-loss observation"))
    session = await p.s.h.store.get_session(p.s.session.id)
    assert session.status.value == "running" and session.metadata["control"]["control_state"] == "interrupt_requested"
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT interrupt_requested FROM {p.s.h.tasks._tasks} WHERE id=%s", (t.a.id,))
        assert cur.fetchone()["interrupt_requested"] is False
        expire_lease(p, cur, "session")
    before = database_digest(p.s)
    with pytest.raises((RuntimeError, ValueError, TaskDeferred)):
        await observe(t, expire=False)
    assert database_digest(p.s) == before and (await p.s.h.tasks.get(t.a.id)).status == "running"
    assert (await p.s.h.store.get_session(p.s.session.id)).metadata["control"]["control_state"] == "interrupt_requested"
    assert len(p.requests) == 2 and len(p.effects) == 1
    assert any(record.message == "controlled_case_approval_expiry_control_rejected"
        and record.recovery_reason == "session_stop_intent" and record.control_state == "interrupt_requested"
        and record.automatic_replay is False for record in caplog.records)
