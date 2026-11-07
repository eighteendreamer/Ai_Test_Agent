"""Formal approval assessment uses original evidence and the shared source."""
from copy import deepcopy
from dataclasses import replace
import asyncio
import json
from threading import Event
from types import SimpleNamespace

import pytest
import pytest_asyncio

from src.runtime.controlled_case_assessment import ControlledCaseAssessments
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.execution_context import framework_owner_scope
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_runtime_results import FrameworkRuntimeResults
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.store import ContinuationLeaseLostError
from src.runtime.task_deferred import TaskDeferred
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest
from tests.test_controlled_case_pending_approvals import pending_formal
from tests.test_controlled_case_approval_result import result_caps
from tests.test_controlled_case_approval_finalization import finalize, write
from tests.test_controlled_case_approval_claim import implementation as continuations, wire
from tests.test_controlled_case_approval_progress import implementation as progress
from tests.test_controlled_case_approval_repark import prepared, repark, implementation as reparks
from tests.test_controlled_case_approval_runtime import ports, owned, expire_lease
from tests.test_controlled_case_approval_successor import submit_a
from tests.test_controlled_case_approval_wait import implementation as waits
from tests.test_controlled_case_projection_parts import checkpoint
from tests import test_framework_chat_models as providers


def reader(t):
    return ControlledCaseResultReader(t.p.s.h.tasks, approval_continuations=t.service,
        capabilities=replace(t.caps, controlled_case_approval_finalization_available=True,
            controlled_case_approval_assessment_available=True))


async def freeze(t, *, load=False):
    with framework_owner_scope(t.a.runtime_owner):
        port = ControlledCaseAssessments(t.p.s.h.tasks)
        return await (port.load if load else port.freeze)(t.a.runtime_owner,
            native=t.outcome.graph_outcome.native_terminal, controlled_case_reader=reader(t))


@pytest_asyncio.fixture
async def approval_assessment_ready(pending_formal, monkeypatch, request):
    p = pending_formal
    options = getattr(request, "param", {})
    expected = {step.item.key: deepcopy(step.item.instructions if step.item.kind == "prepare" else step.content_json)
        for step in p.s.asset.context.steps}
    receipt = {"schema_version": 1, "steps": [{"item_key": key, "status": "passed", "summary": "fixture evidence check",
        "checks": [], "outputs": {}} for key in expected]}
    reply = providers._reply("openai_chat_completions")
    def response(transport):
        assert transport == "openai_chat_completions"
        result = deepcopy(reply)
        raw = deepcopy(receipt)
        kind = options.get("receipt")
        if kind == "empty_checks":
            for step in raw["steps"]:
                step["checks"] = []
        elif kind == "foreign_call":
            raw["steps"][0]["checks"][0]["observations"][0]["call_id"] = "foreign-call"
        elif kind == "wrong_path":
            raw["steps"][0]["checks"][0]["observations"][0]["output_path_tokens"] = ["missing-output"]
        text = json.dumps(raw, ensure_ascii=False)
        result["choices"][0]["message"]["content"] = "not a formal receipt" if kind == "non_json" else text
        return result
    monkeypatch.setattr(providers, "_reply", response)
    async def handle(arguments, context):
        p.effects.append((arguments, context.call_id, context.tool_job_id))
        for step in receipt["steps"]:
            step["checks"] = [{"name": "fixed expected source", "expected_path_tokens": [], "operator": "equals",
                "observations": [{"call_id": context.call_id, "output_path_tokens": ["expectations", step["item_key"]]}]}]
        actual = deepcopy(expected)
        if options.get("receipt") == "false_actual":
            actual[next(iter(actual))] = {"fixture_wrong_actual": True}
        return {"status": "completed", "summary": "fixture only, not a real target", "expectations": actual,
            "artifacts": [{"type": "text", "label": "fixture evidence", "content": "original fixture evidence"}]}
    p.bridge.runtime._tool_runtime_service._handlers["inspect_source"] = handle
    if len(p.outcome.graph_outcome.native_interrupts) == 1:
        root, a = await owned(p, options.get("a_decision", "approved"), path="a.py")
        b, parent = None, None
    else:
        root, b, _, parent = await prepared(p, decision=options.get("b_decision", "denied"), queued=False)
        await repark(p, b)
        a = await submit_a(p, root, options.get("a_decision", "approved"))
        a = await continuations(p).claim(wire(p, a.id), worker_id="approval-assessment-a", capabilities=result_caps())
    service, caps = continuations(p), result_caps()
    runtime, worker = ports(p, caps=caps, continuation=service)
    return SimpleNamespace(p=p, root=root, b=b, parent=parent, a=a, service=service, caps=caps,
        runtime=runtime, worker=worker, receipt=receipt, options=options)


@pytest_asyncio.fixture
async def approval_assessment(approval_assessment_ready):
    t = approval_assessment_ready
    t.outcome = await t.runtime.execute(t.a, executor=t.worker, resource_id="approval-assessment", fencing_token=3)
    await finalize(t)
    return t


@pytest.mark.asyncio
async def test_approval_assessment_preserves_original_lineage_and_judges_real_evidence(approval_assessment, monkeypatch):
    from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService

    t, p = approval_assessment, approval_assessment.p
    original = deepcopy(checkpoint(p).checkpoint_payload)
    predecessors = await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(t.b.id)
    asset = await freeze(t)
    assert asset.scope == "controlled_case_assessment_preparation_only" and asset.completion.status == "passed"
    assert asset.verification_results and all(v.status.value == "passed" and v.evidence for v in asset.verification_results)
    assert (asset.task_id, asset.attempt_id, asset.owner_epoch) == (t.a.id, t.a.attempt_id, t.a.runtime_owner.owner_epoch)
    assert asset.run_item_execution_attempt_id == p.s.attempt.id and asset.input_sha256 == p.s.asset.asset_sha256
    saved = checkpoint(p)
    assert saved.checkpoint_version == 12 and saved.checkpoint_payload["assessment"] == asset.model_dump(mode="json")
    for key in ("admission", "approval_history", "approval_admission", "decision_receipt", "runtime_result_asset", "projection_receipts"):
        assert saved.checkpoint_payload[key] == original[key]
    assert predecessors == (await p.s.h.tasks.get(p.h.task.id), await p.s.h.tasks.get(t.b.id))
    assert (await p.s.h.tasks.get(t.a.id)).status == "running" and (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    before = database_digest(p.s)
    def forbidden(*args, **kwargs):
        raise AssertionError("Retained original Assessment must not be rebuilt")
    monkeypatch.setattr(AgentCaseAssessmentService, "assess_from_evidence", forbidden)
    assert await freeze(t) == await freeze(t, load=True) == asset
    assert checkpoint(p) == saved and database_digest(p.s) == before
    assert len(p.requests) == 2 and len(p.effects) == 1


def test_assessment_writer_is_default_off_and_separate_from_finalization():
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    assert caps.controlled_case_checkpoint_max_version == 13
    assert not caps.controlled_case_approval_assessment_available and not caps.controlled_case_approval_finalization_available


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["max11", "missing_finalizer", "missing_result"])
async def test_assessment_preflight_defers_before_begin_delivery_or_model(approval_assessment_ready, change):
    t, p = approval_assessment_ready, approval_assessment_ready.p
    caps = replace(reader(t)._capabilities, **{"max11": {"controlled_case_checkpoint_max_version": 11},
        "missing_finalizer": {"controlled_case_approval_finalization_available": False},
        "missing_result": {"controlled_case_approval_result_available": False}}[change])
    runtime, worker = ports(p, caps=caps, continuation=t.service)
    before = database_digest(p.s)
    with pytest.raises(TaskDeferred, match="case_.*unavailable"):
        await runtime.execute(t.a, executor=worker, resource_id="no-assessment-before-compatible", fencing_token=3)
    assert database_digest(p.s) == before and (await p.s.h.tasks.get(t.a.id)).status == "claimed"
    assert len(p.requests) == 1 and len(p.effects) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["missing_port", "disabled", "max11"])
async def test_assessment_requires_explicit_original_reader_and_its_own_writer(approval_assessment, change):
    t, p = approval_assessment, approval_assessment.p
    port = None if change == "missing_port" else ControlledCaseResultReader(p.s.h.tasks,
        approval_continuations=t.service, capabilities=replace(reader(t)._capabilities,
            **({"controlled_case_approval_assessment_available": False} if change == "disabled"
                else {"controlled_case_checkpoint_max_version": 11})))
    before = database_digest(p.s)
    with framework_owner_scope(t.a.runtime_owner), pytest.raises(TaskDeferred, match="case_.*unavailable"):
        await ControlledCaseAssessments(p.s.h.tasks).freeze(t.a.runtime_owner,
            native=t.outcome.graph_outcome.native_terminal, controlled_case_reader=port)
    assert checkpoint(p).checkpoint_version == 11 and database_digest(p.s) == before


@pytest.mark.asyncio
async def test_missing_assessment_load_does_not_create_a_verdict(approval_assessment):
    t, p = approval_assessment, approval_assessment.p
    before = database_digest(p.s)
    with pytest.raises(RuntimeError, match="assessment is missing"):
        await freeze(t, load=True)
    assert checkpoint(p).checkpoint_version == 11 and database_digest(p.s) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_assessment_ready", [{"receipt": kind} for kind in ["false_actual", "empty_checks"]], indirect=True)
async def test_model_claimed_pass_does_not_replace_approved_original_evidence(approval_assessment):
    t = approval_assessment
    value = await freeze(t)
    empty = t.options["receipt"] == "empty_checks"
    assert value.completion.status == ("blocked" if empty else "failed")
    assert any(v.status.value == ("not_run" if empty else "failed") for v in value.verification_results)
    assert (await t.p.s.d.runs.get_run(t.p.s.item.run_id)).results == [] and len(t.p.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("approval_assessment_ready", [{"receipt": kind} for kind in ["non_json", "foreign_call", "wrong_path"]], indirect=True)
async def test_invalid_receipt_does_not_create_assessment_or_retry_model(approval_assessment):
    t, p = approval_assessment, approval_assessment.p
    before = database_digest(p.s)
    with pytest.raises(ValueError):
        await freeze(t)
    assert checkpoint(p).checkpoint_version == 11 and database_digest(p.s) == before
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["scope", "missing_native", "native", "session", "owner", "formal"])
async def test_assessment_keeps_exact_native_and_all_three_live_leases(approval_assessment, change):
    t, p = approval_assessment, approval_assessment.p
    native = deepcopy(t.outcome.graph_outcome.native_terminal)
    if change == "native":
        native.values["messages"][-1].content = "foreign native"
    if change in {"session", "owner", "formal"}:
        with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
            expire_lease(p, cur, change)
    before = database_digest(p.s)
    with framework_owner_scope(None if change == "scope" else t.a.runtime_owner), pytest.raises((ValueError, RuntimeError)):
        await ControlledCaseAssessments(p.s.h.tasks).freeze(t.a.runtime_owner,
            native=None if change == "missing_native" else native, controlled_case_reader=reader(t))
    assert database_digest(p.s) == before and checkpoint(p).checkpoint_version == 11


@pytest.mark.asyncio
async def test_schema12_keeps_shared_writes_history_and_session_ack_read_only(approval_assessment, monkeypatch):
    from src.runtime.framework_projection_source import lock_result_source, save_projection_manifest

    t, p = approval_assessment, approval_assessment.p
    asset = await freeze(t)
    before = checkpoint(p)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        source, task = lock_result_source(cur, p.h.settings, t.a.runtime_owner,
            controlled_case_native=t.outcome.graph_outcome.native_terminal, controlled_case_reader=reader(t))
        assert source.original_input == p.s.asset and task["id"] == t.a.id
        updated = save_projection_manifest(cur, p.h.settings, source, source.source_manifest, message_version=27)
        assert updated.original_input == source.original_input and updated.checkpoint.assessment == asset
    assert checkpoint(p) == before
    assert await waits(p).read_state(wire(p, p.h.task.id), capabilities=reader(t)._capabilities) == t.root
    assert await progress(p).read(wire(p, t.b.id), capabilities=reader(t)._capabilities) == t.parent
    await reparks(p).acknowledge_delivery(wire(p, t.b.id), capabilities=reader(t)._capabilities)
    def forbidden(*args, **kwargs):
        raise AssertionError("Committed Session cannot replay finalizer or rebuild Assessment")
    monkeypatch.setattr(p.s.h.sessions, "_finalize_runtime_result", forbidden)
    response = await finalize(t)
    assert response.output.id == t.outcome.result_asset.assistant_message_id
    assert await FrameworkRuntimeResults(p.s.h.tasks).load_controlled_case(t.a.runtime_owner,
        native=t.outcome.graph_outcome.native_terminal, reader=reader(t)) == t.outcome.result_asset
    assert checkpoint(p) == before and await freeze(t, load=True) == asset


@pytest.mark.asyncio
async def test_concurrent_assessment_builds_one_verdict_and_all_inherited_validators_remain(approval_assessment, monkeypatch):
    from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService
    from src.schemas.controlled_case_admission import ControlledCaseApprovalAssessmentCheckpoint

    t, p = approval_assessment, approval_assessment.p
    assess, built = AgentCaseAssessmentService.assess_from_evidence, []
    def count(self, **kwargs):
        result = assess(self, **kwargs)
        built.append(result)
        return result
    monkeypatch.setattr(AgentCaseAssessmentService, "assess_from_evidence", count)
    a, b = await asyncio.gather(freeze(t), freeze(t))
    assert a == b and len(built) == 1
    cls = ControlledCaseApprovalAssessmentCheckpoint
    assert {"require_original", "require_original_approval", "require_part_identities", "require_application_identity",
        "require_assessment_identity"}.issubset(cls.__pydantic_decorators__.model_validators)
    raw = checkpoint(p).checkpoint_payload
    assert cls.model_validate(raw).assessment == a
    bad = deepcopy(raw)
    bad["assessment"]["application_commit_sha256"] = "0" * 64
    from src.schemas.framework_approval import approval_value_hash
    bad["assessment"]["asset_sha256"] = approval_value_hash({k: v for k, v in bad["assessment"].items() if k != "asset_sha256"})
    with pytest.raises(ValueError, match="assessment differs"):
        cls.model_validate(bad)


@pytest.mark.asyncio
@pytest.mark.parametrize("lease", ["session", "owner", "formal"])
async def test_assessment_crossing_last_audit_lease_rolls_back_the_whole_preparation(approval_assessment, monkeypatch, lease):
    t, p = approval_assessment, approval_assessment.p
    append = p.s.h.tasks._sessions.append_event_in_transaction
    def expire_after_audit(cur, session_id, event, *args, **kwargs):
        result = append(cur, session_id, event, *args, **kwargs)
        if event.type == "test_run.case_assessment_prepared":
            expire_lease(p, cur, lease, delay="0.05 seconds")
            cur.execute("SELECT pg_sleep(0.1)")
        return result
    before = database_digest(p.s)
    with monkeypatch.context() as patch:
        patch.setattr(p.s.h.tasks._sessions, "append_event_in_transaction", expire_after_audit)
        with pytest.raises(ContinuationLeaseLostError):
            await freeze(t)
    assert database_digest(p.s) == before and checkpoint(p).checkpoint_version == 11
    assert (await freeze(t)).completion.status == "passed"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["sql_rollback", "ack_loss", "cancel_waiter"])
async def test_assessment_and_audit_commit_atomically_and_unknown_ack_never_reassesses(approval_assessment, monkeypatch, failure):
    from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService

    t, p = approval_assessment, approval_assessment.p
    material, append = ControlledCaseAssessments._material, p.s.h.tasks._sessions.append_event_in_transaction
    entered, release, finished = Event(), Event(), Event()
    def write(*args, **kwargs):
        result = append(*args, **kwargs)
        if args[2].type == "test_run.case_assessment_prepared":
            if failure == "sql_rollback":
                raise RuntimeError("isolated approval Assessment rollback")
            if failure == "cancel_waiter":
                entered.set()
                assert release.wait(60)
        return result
    def complete(self, *args, **kwargs):
        try:
            result = material(self, *args, **kwargs)
            if failure == "ack_loss":
                raise RuntimeError("isolated approval Assessment ACK loss")
            return result
        finally:
            finished.set()
    before = database_digest(p.s)
    with monkeypatch.context() as patch:
        patch.setattr(ControlledCaseAssessments, "_material", complete)
        patch.setattr(p.s.h.tasks._sessions, "append_event_in_transaction", write)
        operation = asyncio.create_task(freeze(t))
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
            with pytest.raises(RuntimeError, match="isolated approval Assessment"):
                await operation
    committed = failure != "sql_rollback"
    assert checkpoint(p).checkpoint_version == (12 if committed else 11)
    if not committed:
        assert database_digest(p.s) == before
    else:
        def forbidden(*args, **kwargs):
            raise AssertionError("Unknown ACK must read the retained Assessment, never judge again")
        monkeypatch.setattr(AgentCaseAssessmentService, "assess_from_evidence", forbidden)
    asset = await freeze(t)
    events = [e for e in await p.s.h.store.list_events(p.s.session.id) if e.type == "test_run.case_assessment_prepared"]
    assert len(events) == 1 and events[0].payload["assessment_sha256"] == asset.asset_sha256
    assert len(p.requests) == 2 and (await p.s.d.runs.get_run(p.s.item.run_id)).results == []


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [False, True])
async def test_runtime_assessment_callback_is_explicit_and_does_not_call_first_settlement(approval_assessment_ready, enabled):
    from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime

    t, p = approval_assessment_ready, approval_assessment_ready.p
    caps = replace(reader(t)._capabilities, controlled_case_approval_assessment_available=enabled)
    _, worker = ports(p, caps=caps, continuation=t.service)
    async def forbidden(*args, **kwargs):
        raise AssertionError("A preparation-only approval Assessment cannot call first-execution settlement")
    outcome = await ControlledCaseRuntime(runtime_service=p.bridge.runtime, session_service=p.s.h.sessions,
        assessment_service=ControlledCaseAssessments(p.s.h.tasks), settlement_service=SimpleNamespace(complete=forbidden)).execute(
            t.a, executor=worker, resource_id="runtime-approval-assessment", fencing_token=3)
    assert (outcome.assessment_asset is not None) == enabled
    assert outcome.settlement_receipt is None and checkpoint(p).checkpoint_version == (12 if enabled else 11)
    assert (await p.s.h.tasks.get(t.a.id)).status == "running" and (await p.s.d.runs.get_run(p.s.item.run_id)).results == []
    assert len(p.requests) == 2 and len(p.effects) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["artifact", "audit", "parent_return", "future_format"])
async def test_retained_assessment_rejects_changed_originals_without_repair(approval_assessment, monkeypatch, changed):
    from src.runtime.controlled_case_assessment import assessment_event

    t, p = approval_assessment, approval_assessment.p
    asset = await freeze(t)
    with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
        if changed == "artifact":
            cur.execute(f"UPDATE {p.h.settings.database.postgres_tool_artifact_table} SET content_text='foreign' WHERE tool_job_id=%s",
                (p.effects[0][2],))
        elif changed == "audit":
            cur.execute(f"UPDATE {p.h.settings.database.postgres_event_table} SET payload=payload || '{{\"foreign\":true}}'::jsonb WHERE id=%s",
                (assessment_event(asset).id,))
        elif changed == "parent_return":
            cur.execute(f"UPDATE {p.s.h.tasks._tasks} SET result_payload=NULL WHERE id=%s", (t.b.id,))
        else:
            saved = checkpoint(p)
            payload = deepcopy(saved.checkpoint_payload)
            payload["future_field"] = True
            p.s.d.runs._write_attempt(cur, saved.model_copy(update={"checkpoint_payload": payload}))
    before = database_digest(p.s)
    with pytest.raises((ValueError, RuntimeError)):
        await freeze(t, load=True)
    assert database_digest(p.s) == before and len(p.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("pending_formal", [{"single_tool": True}], indirect=True)
async def test_schema7_single_approval_assessment_keeps_root_history(approval_assessment):
    t = approval_assessment
    asset = await freeze(t)
    saved = checkpoint(t.p)
    assert asset.completion.status == "passed" and saved.checkpoint_version == 12
    assert saved.checkpoint_payload["approval_history"]["schema_version"] == 7
    assert saved.checkpoint_payload["approval_history"]["state_asset"] == t.root.model_dump(mode="json")
    assert len(t.p.requests) == 2 and len(t.p.effects) == 1
