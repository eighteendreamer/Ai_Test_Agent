"""Public controls around a real approved tool and its native checkpoint."""
from __future__ import annotations

import asyncio
import json
import multiprocessing

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from src.api.routes.sessions import router
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.schemas.framework_graph_input import parse_graph_input_asset
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_runtime import fresh_runtime_harness
from tests.test_framework_approval_graph_input import prepared_approval_runtime
from tests.test_framework_approval_continuation import claim_decision, receipt
from tests.test_framework_task_control import wait_gate


@pytest_asyncio.fixture
async def paused_application_material(prepared_approval_runtime, monkeypatch, request):
    from src.runtime.framework_runtime_results import runtime_result_source
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_runtime_result import FrameworkRuntimeResult

    h = prepared_approval_runtime
    h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": True})
    monitor = asyncio.create_task(asyncio.Event().wait())
    selected = getattr(request, "param", False)
    final_tool = selected.get("final_tool", False) if isinstance(selected, dict) else selected
    unprojected = isinstance(selected, dict) and selected.get("unprojected", False)
    if final_tool:
        previous = await claim_decision(h, key="B")
        await h.sessions.execute_claimed_approval(previous, ownership_monitor=monitor)
        await h.tasks.finish(previous, status="completed", result_status="waiting_approval")
    task = await claim_decision(h, key="A")
    original_handle = h.runtime._tool_runtime_service._handlers["inspect_value"]
    finalize = h.sessions._finalize_runtime_result
    h.pause_finalizer = finalize
    captured = {}

    async def pause_during_tool(arguments, context):
        assert await h.tasks.pause(h.session_id, reason="original application pause material", source="test")
        output = await original_handle(arguments, context)
        if isinstance(selected, dict) and selected.get("approved_object"):
            output["artifacts"] = [{"type": "text", "filename": "approved.txt", "content": "{}"}]
        return output

    async def probe():
        return await h.tasks.pause_request(task.id)

    async def capture_original(**kwargs):
        captured["result"] = FrameworkRuntimeResult.from_result(kwargs["runtime_result"])
        if unprojected:
            raise ConnectionError("controlled pause before application projection")
        return await finalize(**kwargs)

    monkeypatch.setitem(h.runtime._tool_runtime_service._handlers, "inspect_value", pause_during_tool)
    monkeypatch.setattr(h.sessions, "_finalize_runtime_result", capture_original)
    h.runtime.register_pause_probe(h.session_id, probe)
    try:
        if unprojected:
            with pytest.raises(ConnectionError, match="controlled pause before application projection"):
                await h.sessions.execute_claimed_approval(task, ownership_monitor=monitor)
        else:
            response = await h.sessions.execute_claimed_approval(task, ownership_monitor=monitor)
            assert response.session.status.value == "paused"
        # The direct original execution has returned (or its controlled error
        # was observed). A later real Dispatcher owns its own pause probe.
        h.runtime.unregister_pause_probe(h.session_id, probe)
        assert [value for value, _ in h.effects] == (["B", "A"] if final_tool else ["A"])
        h.expected_pause_ids = [] if final_tool else [h.proposals["B"].approval.id]
        result = captured["result"]
        h.pause_producer = task
        stage = h.stages.get(h.initial_task_id, h.session_id)
        prepared = stage.source_manifest["approval_graph_inputs"][task.id]["graph_input_asset"]["runtime_preparation"]
        h.pause_asset_values = dict(schema_version=3, scope="paused_turn_finalization_input",
            binding=h.binding.model_dump(mode="json"), task_id=task.id, attempt_id=task.attempt_id,
            owner_epoch=task.runtime_owner.owner_epoch, input_sha256=stage.input_sha256,
            source_sha256=approval_value_hash(runtime_result_source(stage)), execution_sha256=stage.execution_sha256,
            model_calls_sha256=approval_value_hash((await h.calls.snapshot(h.binding)).model_dump(mode="json")),
            tool_jobs_sha256=approval_value_hash([job.model_dump(mode="json") for job in sorted(
                (job for job in await h.jobs.list_jobs(session_id=h.session_id) if job.turn_id == h.binding.turn_id),
                key=lambda job: job.id)]), runtime_result=result.model_dump(mode="json"),
            assistant_message_id=prepared["identity"]["assistant_message_id"],
            user_message=prepared["initial_state"]["user_message"], verification_results=[],
            projection_at=result.events[-1].model_dump(mode="json")["timestamp"])
        h.pause_original_result = result
        yield h
    finally:
        h.runtime.unregister_pause_probe(h.session_id, probe)
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [False, True], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_original_pause_result_has_its_own_strict_material_scope(paused_application_material):
    from pydantic import ValidationError
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_runtime_result import FrameworkRuntimeResultAsset, FrameworkPausedRuntimeResultAsset

    h = paused_application_material
    raw = {**h.pause_asset_values, "asset_sha256": approval_value_hash(h.pause_asset_values)}
    asset = FrameworkPausedRuntimeResultAsset.model_validate(raw)
    assert FrameworkPausedRuntimeResultAsset.model_validate_json(asset.model_dump_json()) == asset
    # Durable Any fields encode nested datetimes as JSON strings. Compare the
    # entire original wire value, including every native message and metadata.
    assert asset.runtime_result.model_dump(mode="json") == h.pause_original_result.model_dump(mode="json")
    assert asset.runtime_result.restore().snapshot.model_dump(mode="json") == h.pause_original_result.snapshot.model_dump(mode="json")
    assert asset.runtime_result.pending_turn["pending_approval_ids"] == h.expected_pause_ids
    assert asset.event_id("turn.paused") != asset.event_id("turn.completed")
    with pytest.raises(ValidationError):
        FrameworkRuntimeResultAsset.model_validate(raw)
    with pytest.raises(ValidationError):
        FrameworkRuntimeResultAsset.model_validate(asset)
    completed_selector = {**raw, "schema_version": 1, "scope": "completed_message_finalization_input"}
    completed_selector["asset_sha256"] = approval_value_hash({key: value for key, value in completed_selector.items()
        if key != "asset_sha256"})
    with pytest.raises(ValidationError, match="not a completed application result"):
        FrameworkRuntimeResultAsset.model_validate(completed_selector)


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_rehashed_pause_material_rejects_internal_scope_and_projection_drift(paused_application_material):
    from copy import deepcopy
    from pydantic import ValidationError
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_runtime_result import FrameworkPausedRuntimeResultAsset

    h = paused_application_material
    for drift in ("completed", "output", "snapshot_messages", "reason", "pending", "approvals",
        "snapshot_pause", "terminal_proof", "event_suffix", "projection_time", "foreign_event", "future_pause",
        "bad_pending_id", "bad_approval_id", "missing_messages", "missing_event_log"):
        values = deepcopy(h.pause_asset_values)
        result = values["runtime_result"]
        state, snapshot = result["state"], result["snapshot"]
        if drift == "completed":
            state["control_state"] = state["termination_reason"] = snapshot["stage"] = "completed"
        elif drift == "output": result["output_text"] = "must not publish an answer"
        elif drift == "snapshot_messages": snapshot["graph_state"]["framework_messages"] = []
        elif drift == "reason": result["pending_turn"]["native_pause"]["reason"] = "foreign"
        elif drift == "pending": result["pending_turn"]["pending_approval_ids"] = []
        elif drift == "approvals": result["approvals"] = []
        elif drift == "snapshot_pause": snapshot["graph_state"]["model_response_summary"]["native_pause"]["checkpoint_id"] = "foreign"
        elif drift == "terminal_proof": state["model_response_summary"]["native_terminal"] = {"checkpoint_id": "foreign"}
        elif drift == "event_suffix": result["events"] = result["events"][:-1]
        elif drift == "projection_time": values["projection_at"] = "2026-01-01T00:00:00"
        elif drift == "foreign_event": result["events"][-1]["session_id"] = "foreign"
        elif drift == "future_pause": state["model_response_summary"]["native_pause"]["schema_version"] = 999
        elif drift == "bad_pending_id": result["pending_turn"]["pending_approval_ids"] = [{}]
        elif drift == "bad_approval_id": result["approvals"][0]["id"] = {}
        elif drift == "missing_messages":
            state["framework_messages"] = snapshot["graph_state"]["framework_messages"] = ""
        elif drift == "missing_event_log": state["event_log"] = None
        with pytest.raises(ValidationError):
            FrameworkPausedRuntimeResultAsset.model_validate({**values, "asset_sha256": approval_value_hash(values)})


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [False, True], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_paused_result_reader_authenticates_originals_without_writes(paused_application_material, monkeypatch):
    from src.schemas.framework_approval import approval_value_hash
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from langgraph.pregel.main import Pregel

    h = paused_application_material
    events = await h.store.list_events(h.session_id, limit=None)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    jobs = await h.jobs.list_jobs(session_id=h.session_id)
    budget = await h.calls.snapshot(h.binding)
    original = await h.tasks.get(h.pause_producer.id)

    async def forbidden(*args, **kwargs):
        raise AssertionError("Original pause reader must never execute the graph")

    monkeypatch.setattr(Pregel, "ainvoke", forbidden)
    monkeypatch.setattr(Pregel, "astream", forbidden)
    raw = {**h.pause_asset_values, "asset_sha256": approval_value_hash(h.pause_asset_values)}
    results = FrameworkRuntimeResults(h.tasks)
    asset = await results.read_paused_original(h.binding, original.id, raw,
        continuation=h.runtime._framework_approval_continuation)
    assert asset.model_dump(mode="json") == raw
    assert await results.read_paused_original(h.binding, original.id, raw,
        continuation=h.runtime._framework_approval_continuation) == asset
    assert await h.store.list_events(h.session_id, limit=None) == events
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert await h.jobs.list_jobs(session_id=h.session_id) == jobs
    assert await h.calls.snapshot(h.binding) == budget
    assert await h.tasks.get(original.id) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
    pytest.param({"harness_options": {"pause_requests_enabled": True}, "ordinary_before_approval": True,
        "refuse_ordinary": True, "transcript_lifecycle": True}, id="jobless"),
], indirect=True)
async def test_paused_result_original_reader_rejects_database_and_native_drift(paused_application_material):
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired, message_stage_table
    from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired, framework_approval_tables
    from src.runtime.framework_runtime_results import require_paused_original_in_transaction
    from src.schemas.framework_approval import approval_value_hash
    from copy import deepcopy

    h = paused_application_material
    raw = {**h.pause_asset_values, "asset_sha256": approval_value_hash(h.pause_asset_values)}
    for drift in ("root_input", "producer", "pause_reason", "job", "decision", "approval", "event", "preparation", "native",
        "raw_messages", "raw_pending", "raw_verification", "raw_tool_message", "snapshot_tool_records", "root_user",
        "raw_rules", "raw_user", "raw_budget", "raw_nested_pending"):
        value = deepcopy(raw)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            try:
                if drift == "root_input":
                    cur.execute(f"UPDATE {h.tasks._tasks} SET input_hash=%s WHERE id=%s", ("0" * 64, h.initial_task_id))
                elif drift == "producer":
                    cur.execute(f"UPDATE {h.settings.database.postgres_agent_attempt_table} SET worker_id='foreign' WHERE id=%s",
                        (h.pause_producer.attempt_id,))
                elif drift == "pause_reason":
                    cur.execute(f"UPDATE {h.tasks._tasks} SET pause_reason='foreign' WHERE id=%s", (h.pause_producer.id,))
                elif drift == "job":
                    cur.execute(f"UPDATE {h.settings.database.postgres_tool_job_table} SET summary='foreign' WHERE id=%s",
                        (h.proposals["B"].job.id,))
                elif drift == "decision":
                    _, table = framework_approval_tables(h.settings)
                    cur.execute(f"UPDATE {table} SET proof='{{}}'::jsonb WHERE approval_id=%s", (h.proposals["A"].approval.id,))
                elif drift == "approval":
                    cur.execute(f"UPDATE {h.settings.database.postgres_approval_table} SET status='approved' WHERE id=%s",
                        (h.proposals["B"].approval.id,))
                elif drift == "event":
                    cur.execute(f"UPDATE {h.settings.database.postgres_event_table} SET payload=payload || '{{\"foreign\":true}}'::jsonb WHERE id=%s",
                        (h.pause_original_result.events[-1].id,))
                elif drift == "preparation":
                    cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=jsonb_set(record,'{{source_sha256}}',%s::jsonb) WHERE binding_id=%s",
                        (json.dumps("0" * 64), h.binding.binding_id))
                elif drift == "native":
                    from psycopg import sql
                    cur.execute(sql.SQL("DELETE FROM {} WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s").format(
                        sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoints")),
                        (h.binding.thread_id, h.binding.checkpoint_namespace,
                            raw["runtime_result"]["pending_turn"]["native_pause"]["checkpoint_id"]))
                elif drift == "raw_messages":
                    for state in (value["runtime_result"]["state"], value["runtime_result"]["snapshot"]["graph_state"]):
                        state["framework_messages"][0]["data"]["content"] = "foreign"
                elif drift == "raw_pending":
                    value["runtime_result"]["approvals"][0]["reason"] = "foreign"
                    for state in (value["runtime_result"]["state"], value["runtime_result"]["snapshot"]["graph_state"]):
                        state["pending_approvals"][0]["reason"] = "foreign"
                elif drift == "raw_verification":
                    value["verification_results"] = [{"invalid": "foreign"}]
                elif drift == "raw_tool_message": value["runtime_result"]["tool_messages"][0]["content"] = "foreign"
                elif drift == "snapshot_tool_records":
                    value["runtime_result"]["snapshot"]["graph_state"]["tool_results"][0]["summary"] = "foreign"
                elif drift == "root_user":
                    root = await h.tasks.get(h.initial_task_id)
                    cur.execute(f"UPDATE {h.settings.database.postgres_message_table} SET content='foreign' WHERE id=%s",
                        (root.user_message_id,))
                elif drift in {"raw_rules", "raw_user", "raw_budget"}:
                    from src.application.runtime.turn_projection import project_runtime_snapshot
                    from src.schemas.session import SessionSnapshot

                    state = value["runtime_result"]["state"]
                    if drift == "raw_rules": state["context_bundle"].pop("framework_verification_preparation")
                    elif drift == "raw_user": state["user_message"] = "foreign user message"
                    else: state["model_response_summary"]["root_model_budget"] = {"foreign": True}
                    snapshot = SessionSnapshot.model_validate(value["runtime_result"]["snapshot"])
                    value["runtime_result"]["snapshot"] = project_runtime_snapshot(session_id=h.session_id,
                        state=state, snapshot_id=snapshot.id, version=snapshot.version,
                        created_at=snapshot.created_at).model_dump(mode="json")
                elif drift == "raw_nested_pending":
                    for pending in (value["runtime_result"]["pending_turn"], value["runtime_result"]["state"]["pending_turn"],
                        value["runtime_result"]["snapshot"]["graph_state"]["pending_turn"]):
                        pending["graph_state"]["tool_results"][0]["summary"] = "foreign nested continuation"
                value["asset_sha256"] = approval_value_hash({key: item for key, item in value.items() if key != "asset_sha256"})
                with pytest.raises((FrameworkMessageStageRecoveryRequired, FrameworkApprovalRecoveryRequired, ValueError)):
                    require_paused_original_in_transaction(cur, h.tasks, h.binding, h.pause_producer.id, value,
                        continuation=h.runtime._framework_approval_continuation)
            finally:
                conn.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_explicit_pause_material_freeze_is_owned_immutable_and_requires_new_reader(paused_application_material):
    from copy import deepcopy
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from src.runtime.framework_message_stages import (
        FrameworkMessageStageRecoveryRequired, message_stage_material_schemas, validate_message_stage,
    )
    from src.runtime.store import ContinuationLeaseLostError
    from src.runtime.task_deferred import TaskDeferred
    from src.schemas.framework_approval import approval_value_hash

    h = paused_application_material
    values = h.pause_asset_values
    results = FrameworkRuntimeResults(h.tasks)
    arguments = dict(runtime_result=h.pause_original_result.restore(),
        assistant_message_id=values["assistant_message_id"], user_message=values["user_message"], verification_results=[])
    events = await h.store.list_events(h.session_id, limit=None)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    original = await h.tasks.get(h.pause_producer.id)
    asset = await results.freeze_paused(h.pause_producer.runtime_owner, continuation=h.runtime._framework_approval_continuation,
        **arguments)
    assert asset.scope == "paused_turn_finalization_input" and asset.model_dump(mode="json")["schema_version"] == 3
    stage = h.stages.get(h.initial_task_id, h.session_id)
    assert stage.schema_version == 40 and stage.source_manifest["paused_runtime_result_asset"] == asset.model_dump(mode="json")
    assert "runtime_result_asset" not in stage.source_manifest and "application_projection_commit" not in stage.source_manifest
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
    from src.runtime.framework_approval_recovery import require_native_recovery_scope

    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        with pytest.raises(FrameworkApprovalRecoveryRequired, match="finalization-only"):
            require_native_recovery_scope(cur, h.settings, h.binding)
    assert await results.freeze_paused(h.pause_producer.runtime_owner,
        continuation=h.runtime._framework_approval_continuation, **arguments) == asset
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert await h.store.get_latest_snapshot(h.session_id) == snapshot
    assert await h.store.list_events(h.session_id, limit=None) == events
    assert await h.tasks.get(original.id) == original
    capability = FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True)
    assert capability.require_message_stage_format(stage.model_dump(mode="json")) == stage
    with pytest.raises(TaskDeferred, match="message_stage_unavailable"):
        FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True, message_stage_max_version=39).require_message_stage_format(
            stage.model_dump(mode="json"))
    schemas = message_stage_material_schemas()
    assert schemas["paused_runtime_result_asset"]["properties"]["scope"]["const"] == "paused_turn_finalization_input"
    invalid = deepcopy(stage.model_dump(mode="json"))
    invalid["schema_version"] = 39
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="stage40"):
        validate_message_stage(invalid)
    changed = deepcopy(arguments)
    changed["assistant_message_id"] = "foreign"
    with pytest.raises(FrameworkMessageStageRecoveryRequired):
        await results.freeze_paused(h.pause_producer.runtime_owner,
            continuation=h.runtime._framework_approval_continuation, **changed)
    assert await h.store.renew_turn_execution(h.session_id, original.lease_token, 0)
    with pytest.raises(ContinuationLeaseLostError):
        await results.freeze_paused(h.pause_producer.runtime_owner,
            continuation=h.runtime._framework_approval_continuation, **arguments)
    assert h.stages.get(h.initial_task_id, h.session_id) == stage


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_paused_snapshot_uses_original_part_writer_and_never_overwrites_its_row(paused_application_material, monkeypatch):
    from src.runtime.framework_application_projection import FrameworkProjectionWrite
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from src.runtime.execution_context import framework_owner_scope
    from src.schemas.framework_approval import approval_value_hash

    h = paused_application_material
    # The controlled exception uses the original Session error path, which
    # does not revoke this still-live owner. No original projection is deleted.
    owner = h.pause_producer.runtime_owner
    asset = await FrameworkRuntimeResults(h.tasks).freeze_paused(owner,
        continuation=h.runtime._framework_approval_continuation,
        runtime_result=h.pause_original_result.restore(), assistant_message_id=h.pause_asset_values["assistant_message_id"],
        user_message=h.pause_asset_values["user_message"], verification_results=[])
    assert await h.store.get_latest_snapshot(h.session_id) is None
    write = FrameworkProjectionWrite(owner=owner, snapshot_id=asset.runtime_result.snapshot.id,
        snapshot_sha256=approval_value_hash(
            asset.runtime_result.snapshot.model_dump(mode="json")["graph_state"]),
        output_message_id=None, runtime_result_asset_sha256=asset.asset_sha256)
    arguments = dict(turn_lease_token=h.pause_producer.lease_token, framework_projection=write)
    events_before = await h.store.list_events(h.session_id, limit=None)
    from src.runtime import framework_application_projection as parts_module

    stage_before_events = h.stages.get(h.initial_task_id, h.session_id)
    record_events = parts_module.save_event_projection_commits

    def fail_after_original_event_receipt(*args, **kwargs):
        record_events(*args, **kwargs)
        raise ConnectionError("controlled pause event/receipt commit rollback")

    with framework_owner_scope(owner), monkeypatch.context() as patch:
        patch.setattr(parts_module, "save_event_projection_commits", fail_after_original_event_receipt)
        with pytest.raises(ConnectionError, match="event/receipt commit rollback"):
            await h.store.append_projected_events(h.session_id, asset.runtime_result.events, **arguments)
    assert h.stages.get(h.initial_task_id, h.session_id) == stage_before_events
    assert await h.store.list_events(h.session_id, limit=None) == events_before
    with framework_owner_scope(owner):
        await h.store.append_projected_events(h.session_id, asset.runtime_result.events, **arguments)
        event_stage = h.stages.get(h.initial_task_id, h.session_id)
        assert "event_projection_commits" not in event_stage.source_manifest
        assert set(event_stage.source_manifest["paused_projection_parts"]["event_projection_commits"]["event_hashes"]) == {
            event.id for event in asset.runtime_result.events}
        await h.store.append_projected_events(h.session_id, asset.runtime_result.events, **arguments)
        assert h.stages.get(h.initial_task_id, h.session_id) == event_stage
        assert await h.store.list_events(h.session_id, limit=None) == events_before
        changed_event = asset.runtime_result.events[-1].model_copy(deep=True)
        changed_event.payload["message"] = "foreign original event"
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="frozen runtime event"):
            await h.store.append_projected_events(h.session_id, [changed_event], **arguments)
        assert h.stages.get(h.initial_task_id, h.session_id) == event_stage
    before = h.stages.get(h.initial_task_id, h.session_id)
    record_part = parts_module.record_snapshot_projection

    def fail_after_original_receipt(*args, **kwargs):
        record_part(*args, **kwargs)
        raise ConnectionError("controlled pause snapshot/receipt commit rollback")

    with framework_owner_scope(owner), monkeypatch.context() as patch:
        patch.setattr(parts_module, "record_snapshot_projection", fail_after_original_receipt)
        with pytest.raises(ConnectionError, match="snapshot/receipt commit rollback"):
            await h.store.save_snapshot(h.session_id, asset.runtime_result.snapshot, **arguments)
    assert await h.store.get_latest_snapshot(h.session_id) is None
    assert h.stages.get(h.initial_task_id, h.session_id) == before
    with framework_owner_scope(owner):
        first = await h.store.save_snapshot(h.session_id, asset.runtime_result.snapshot, **arguments)
        assert first is not None and first.model_dump(mode="json") == asset.runtime_result.snapshot.model_dump(mode="json")
        stage = h.stages.get(h.initial_task_id, h.session_id)
        assert stage.schema_version == 41
        from src.runtime.task_deferred import TaskDeferred

        with pytest.raises(TaskDeferred, match="message_stage_unavailable"):
            FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True,
                message_stage_max_version=40).require_message_stage_format(stage.model_dump(mode="json"))
        assert "snapshot_projection_commit" not in stage.source_manifest
        parts = stage.source_manifest["paused_projection_parts"]
        assert parts["snapshot_projection_commit"]["runtime_result_asset_sha256"] == asset.asset_sha256
        assert parts["snapshot_projection_commit"]["snapshot_id"] == first.id
        assert await h.store.save_snapshot(h.session_id, asset.runtime_result.snapshot, **arguments) == first
        assert h.stages.get(h.initial_task_id, h.session_id) == stage
        assert await FrameworkRuntimeResults(h.tasks).freeze_paused(owner,
            continuation=h.runtime._framework_approval_continuation,
            runtime_result=h.pause_original_result.restore(), assistant_message_id=h.pause_asset_values["assistant_message_id"],
            user_message=h.pause_asset_values["user_message"], verification_results=[]) == asset
        assert h.stages.get(h.initial_task_id, h.session_id) == stage
        changed = asset.runtime_result.snapshot.model_copy(deep=True)
        changed.graph_state["tool_results"][0]["summary"] = "foreign overwrite"
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="write intent"):
            await h.store.save_snapshot(h.session_id, changed, **arguments)
        assert await h.store.get_latest_snapshot(h.session_id) == first
        assert h.stages.get(h.initial_task_id, h.session_id) == stage
    from src.infrastructure.postgres_runtime import postgres_connect

    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} SET graph_state=graph_state || '{{\"foreign\":true}}'::jsonb WHERE id=%s",
            (first.id,))
    with framework_owner_scope(owner), pytest.raises(FrameworkMessageStageRecoveryRequired, match="projection receipt"):
        await h.store.save_snapshot(h.session_id, asset.runtime_result.snapshot, **arguments)
    assert (await h.store.get_latest_snapshot(h.session_id)).graph_state["foreign"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_same_finalizer_commits_paused_result_without_a_completed_proof(paused_application_material, monkeypatch):
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from src.runtime.execution_context import framework_owner_scope
    from src.schemas.framework_projection_commit import FrameworkProjectionCommit, FrameworkPausedProjectionCommit
    from pydantic import ValidationError

    h = paused_application_material
    owner = h.pause_producer.runtime_owner
    asset = await FrameworkRuntimeResults(h.tasks).freeze_paused(owner,
        continuation=h.runtime._framework_approval_continuation,
        runtime_result=h.pause_original_result.restore(), assistant_message_id=h.pause_asset_values["assistant_message_id"],
        user_message=h.pause_asset_values["user_message"], verification_results=[])
    jobs, budget = await h.jobs.list_jobs(session_id=h.session_id), await h.calls.snapshot(h.binding)

    from src.runtime import framework_projection_source as source_module

    save_parts = source_module.save_projection_manifest

    def fail_after_paused_application_commit(cur, settings, source, manifest, **kwargs):
        result = save_parts(cur, settings, source, manifest, **kwargs)
        if isinstance(source, source_module.PausedProjectionSource) and "application_projection_commit" in manifest:
            raise ConnectionError("controlled paused application transaction rollback")
        return result

    async def finalize():
        return await h.pause_finalizer(session=await h.store.get_session(h.session_id),
            runtime_result=asset.runtime_result.restore(), assistant_message_id=asset.assistant_message_id,
            user_message_override=asset.user_message, turn_lease_token=h.pause_producer.lease_token,
            projection_owner=owner, projection_asset=asset)

    with framework_owner_scope(owner), monkeypatch.context() as patch:
        patch.setattr(source_module, "save_projection_manifest", fail_after_paused_application_commit)
        with pytest.raises(ConnectionError, match="paused application transaction rollback"):
            await finalize()
    partial = h.stages.get(h.initial_task_id, h.session_id)
    assert partial.source_manifest["paused_projection_parts"]["schema_version"] == 1
    assert "application_projection_commit" not in partial.source_manifest["paused_projection_parts"]
    assert (await h.store.get_session(h.session_id)).status.value != "paused"
    original_snapshot = await h.store.get_latest_snapshot(h.session_id)
    assert original_snapshot.model_dump(mode="json") == asset.runtime_result.snapshot.model_dump(mode="json")
    with framework_owner_scope(owner):
        response = await finalize()
    assert response.session.status.value == "paused"
    assert await h.jobs.list_jobs(session_id=h.session_id) == jobs and await h.calls.snapshot(h.binding) == budget
    assert [value for value, _ in h.effects] == ["A"] and receipt(h, "B") is None
    assert (await h.tasks.get(owner.task_id)).status == "running", "Application commit must not silently settle Task"
    stage = h.stages.get(h.initial_task_id, h.session_id)
    assert stage.schema_version == 42
    from src.runtime.task_deferred import TaskDeferred

    with pytest.raises(TaskDeferred, match="message_stage_unavailable"):
        FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True, message_stage_max_version=41).require_message_stage_format(
            stage.model_dump(mode="json"))
    assert stage.phase == "runtime_submitted" and "application_projection_commit" not in stage.source_manifest
    parts = stage.source_manifest["paused_projection_parts"]
    commit = FrameworkPausedProjectionCommit.model_validate(parts["application_projection_commit"])
    assert commit.control["control_state"] == "paused" and commit.control["is_resumable"]
    assert commit.output_message_id is None and commit.snapshot_id == asset.runtime_result.snapshot.id
    with pytest.raises(ValidationError):
        FrameworkProjectionCommit.model_validate(commit.model_dump(mode="json"))
    with pytest.raises(ValidationError):
        FrameworkProjectionCommit.model_validate(commit)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    assert snapshot.model_dump(mode="json") == asset.runtime_result.snapshot.model_dump(mode="json")
    assert (await h.store.get_session(h.session_id)).metadata["pending_turn"] == snapshot.graph_state["pending_turn"]
    assert not any(event.type == "turn.completed" for event in response.events)
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_application_projection import require_paused_application_commit
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        session = h.tasks._lock_session(cur, h.session_id)
        assert require_paused_application_commit(cur, h.settings, session, h.binding, stage) == commit
    for drift in ("pending", "snapshot", "event", "tool", "control_proof", "signature_time"):
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            try:
                if drift == "pending":
                    cur.execute(f"UPDATE {h.settings.database.postgres_session_table} SET metadata=jsonb_set(metadata,'{{pending_turn}}','{{}}') WHERE id=%s", (h.session_id,))
                elif drift == "snapshot":
                    cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} SET graph_state=graph_state || '{{\"foreign\":true}}'::jsonb WHERE id=%s", (snapshot.id,))
                elif drift == "event":
                    cur.execute(f"UPDATE {h.settings.database.postgres_event_table} SET payload=payload || '{{\"foreign\":true}}'::jsonb WHERE id=%s", (next(iter(commit.event_hashes)),))
                elif drift == "tool":
                    cur.execute(f"UPDATE {h.settings.database.postgres_tool_job_table} SET summary='foreign' WHERE id=%s", (h.proposals["B"].job.id,))
                else:
                    from copy import deepcopy
                    changed = deepcopy(stage)
                    if drift == "control_proof":
                        changed.source_manifest["paused_projection_parts"]["application_projection_commit"]["control"]["control_state"] = "completed"
                    else:
                        changed.source_manifest["paused_projection_parts"]["application_projection_commit"]["committed_at"] = "2026-01-01T00:00:00Z"
                session = h.tasks._lock_session(cur, h.session_id)
                with pytest.raises((FrameworkMessageStageRecoveryRequired, ValueError)):
                    require_paused_application_commit(cur, h.settings, session, h.binding,
                        changed if drift in {"control_proof", "signature_time"} else stage)
            finally:
                conn.rollback()


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [
    {"unprojected": True}, {"unprojected": True, "final_tool": True},
], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_original_pause_owner_settles_only_its_committed_paused_result(paused_application_material, monkeypatch):
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.execution_context import framework_owner_scope
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
    from src.runtime.postgres_runtime_owner import runtime_owner_table
    from src.runtime.store import ContinuationLeaseLostError

    h = paused_application_material
    task, owner = h.pause_producer, h.pause_producer.runtime_owner
    asset = await FrameworkRuntimeResults(h.tasks).freeze_paused(owner,
        continuation=h.runtime._framework_approval_continuation,
        runtime_result=h.pause_original_result.restore(), assistant_message_id=h.pause_asset_values["assistant_message_id"],
        user_message=h.pause_asset_values["user_message"], verification_results=[])
    original = await h.tasks.get(task.id)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="stage42"):
        await h.tasks.finish(task, status="paused", result_status="paused")
    assert await h.tasks.get(task.id) == original
    for status, result in (("completed", "completed"), ("completed", "paused"), ("paused", "completed")):
        with pytest.raises(FrameworkApprovalRecoveryRequired, match="paused status and result"):
            await h.tasks.finish(task, status=status, result_status=result)
        assert await h.tasks.get(task.id) == original

    with framework_owner_scope(owner):
        await h.pause_finalizer(session=await h.store.get_session(h.session_id),
            runtime_result=asset.runtime_result.restore(), assistant_message_id=asset.assistant_message_id,
            user_message_override=asset.user_message, turn_lease_token=task.lease_token,
            projection_owner=owner, projection_asset=asset)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    session = await h.store.get_session(h.session_id)
    events = await h.store.list_events(h.session_id, limit=None)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    jobs, budget = await h.jobs.list_jobs(session_id=h.session_id), await h.calls.snapshot(h.binding)

    with pytest.raises(FrameworkApprovalRecoveryRequired, match="paused status and result"):
        await h.tasks.finish(task, status="completed", result_status="completed")
    foreign = task.model_copy(update={"runtime_owner": owner.model_copy(update={"owner_epoch": owner.owner_epoch+1})})
    with pytest.raises(ContinuationLeaseLostError):
        await h.tasks.finish(foreign, status="paused", result_status="paused")

    lock_session = h.tasks._lock_session
    for drift in ("status", "control", "input"):
        def change_original_in_transaction(cur, session_id):
            if drift == "status":
                cur.execute(f"UPDATE {h.tasks._session_table} SET status='running' WHERE id=%s", (session_id,))
            elif drift == "control":
                cur.execute(f"UPDATE {h.tasks._session_table} SET metadata=jsonb_set(metadata,'{{control,is_resumable}}','false') WHERE id=%s", (session_id,))
            else:
                cur.execute(f"UPDATE {h.tasks._tasks} SET input_hash=%s WHERE id=%s", ("0"*64, task.id))
            return lock_session(cur, session_id)

        with monkeypatch.context() as patch:
            patch.setattr(h.tasks, "_lock_session", change_original_in_transaction)
            with pytest.raises(FrameworkApprovalRecoveryRequired, match="committed Session control|predecessor input changed"):
                await h.tasks.finish(task, status="paused", result_status="paused")
        assert await h.tasks.get(task.id) == original
        assert await h.store.get_session(h.session_id) == session

    # The proof read can block. Expiry AFTER that read must roll back all Task,
    # attempt and lease changes; a check only before the read cannot suffice.
    from src.runtime import framework_application_projection as application_module

    read_commit = application_module.require_paused_application_commit

    def expire_after_original_read(cur, settings, locked_session, binding, supplied_stage):
        proof = read_commit(cur, settings, locked_session, binding, supplied_stage)
        cur.execute(f"UPDATE {runtime_owner_table(settings)} SET expires_at=clock_timestamp()-INTERVAL '1 second' WHERE binding_id=%s",
            (binding.binding_id,))
        return proof

    with monkeypatch.context() as patch:
        patch.setattr(application_module, "require_paused_application_commit", expire_after_original_read)
        with pytest.raises(ContinuationLeaseLostError):
            await h.tasks.finish(task, status="paused", result_status="paused")
    assert await h.tasks.get(task.id) == original
    assert await h.store.get_session(h.session_id) == session
    assert await h.store.list_events(h.session_id, limit=None) == events
    assert h.stages.get(h.initial_task_id, h.session_id) == stage

    write_event = h.tasks._event

    def fail_after_settlement_event(cur, row, event_type, payload):
        write_event(cur, row, event_type, payload)
        if event_type == "agent_task.paused":
            raise ConnectionError("controlled original pause settlement rollback")

    with monkeypatch.context() as patch:
        patch.setattr(h.tasks, "_event", fail_after_settlement_event)
        with pytest.raises(ConnectionError, match="pause settlement rollback"):
            await h.tasks.finish(task, status="paused", result_status="paused")
    assert await h.tasks.get(task.id) == original
    assert await h.store.get_session(h.session_id) == session
    assert await h.store.list_events(h.session_id, limit=None) == events
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT status,finished_at FROM {h.tasks._attempts} WHERE id=%s", (task.attempt_id,))
        assert cur.fetchone() == {"status": "running", "finished_at": None}

    await h.tasks.finish(task, status="paused", result_status="paused")
    settled = await h.tasks.get(task.id)
    assert settled.status == settled.result_status == "paused"
    assert (settled.attempt_id, settled.attempt_no, settled.lease_token) == (task.attempt_id, task.attempt_no, task.lease_token)
    paused_session = await h.store.get_session(h.session_id)
    assert paused_session.status.value == "paused" and paused_session.metadata["pending_turn"] == session.metadata["pending_turn"]
    assert paused_session.metadata["control"] == session.metadata["control"]
    assert not any(key.startswith("turn_lease_") for key in paused_session.metadata)
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert await h.store.get_latest_snapshot(h.session_id) == snapshot
    assert await h.jobs.list_jobs(session_id=h.session_id) == jobs and await h.calls.snapshot(h.binding) == budget
    if h.expected_pause_ids:
        assert receipt(h, "B") is None
    else:
        assert receipt(h, "B").applied_at is not None
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT status,finished_at FROM {h.tasks._attempts} WHERE id=%s", (task.attempt_id,))
        attempt = cur.fetchone()
        assert attempt["status"] == "paused" and attempt["finished_at"] is not None
        cur.execute(f"SELECT execution_state FROM {runtime_owner_table(h.settings)} WHERE binding_id=%s", (h.binding.binding_id,))
        assert cur.fetchone()["execution_state"] == "paused"
        from src.runtime.framework_application_projection import require_paused_application_commit

        proof = require_paused_application_commit(cur, h.settings, h.tasks._lock_session(cur, h.session_id), h.binding, stage)
        assert (proof.task_id, proof.attempt_id, proof.owner_epoch) == (task.id, task.attempt_id, owner.owner_epoch)
    after_events = await h.store.list_events(h.session_id, limit=None)
    assert len(after_events) == len(events)+1 and after_events[-1].type == "agent_task.paused"
    assert after_events[-1].payload["execution_returned"] is True
    with pytest.raises(ContinuationLeaseLostError):
        await h.tasks.finish(task, status="paused", result_status="paused")
    assert await h.store.list_events(h.session_id, limit=None) == after_events


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [
    {"unprojected": True}, {"unprojected": True, "final_tool": True},
], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_expired_original_pause_commit_keeps_session_paused_for_reconciliation(paused_application_material, monkeypatch):
    from src.runtime.postgres_runtime_owner import runtime_owner_table
    from src.runtime.execution_context import framework_owner_scope
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from src.runtime.store import ContinuationLeaseLostError
    from src.runtime.task_deferred import TaskDeferred
    from tests.test_framework_projected_settlement import attempts

    h = paused_application_material
    task, owner = h.pause_producer, h.pause_producer.runtime_owner
    asset = await FrameworkRuntimeResults(h.tasks).freeze_paused(owner,
        continuation=h.runtime._framework_approval_continuation,
        runtime_result=h.pause_original_result.restore(), assistant_message_id=h.pause_asset_values["assistant_message_id"],
        user_message=h.pause_asset_values["user_message"], verification_results=[])
    with framework_owner_scope(owner):
        await h.pause_finalizer(session=await h.store.get_session(h.session_id),
            runtime_result=asset.runtime_result.restore(), assistant_message_id=asset.assistant_message_id,
            user_message_override=asset.user_message, turn_lease_token=task.lease_token,
            projection_owner=owner, projection_asset=asset)
    original = await h.tasks.get(task.id)
    with pytest.raises(TaskDeferred):
        await h.tasks.claim(task.id, worker_id="live-pause-observer", expected_binding=h.binding)
    assert await h.tasks.get(task.id) == original
    stage = h.stages.get(h.initial_task_id, h.session_id)
    session = await h.store.get_session(h.session_id)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    jobs, budget = await h.jobs.list_jobs(session_id=h.session_id), await h.calls.snapshot(h.binding)
    events = await h.store.list_events(h.session_id, limit=None)
    effects = list(h.effects)
    assert await h.store.renew_turn_execution(h.session_id, task.lease_token, 0)
    lock_session = h.tasks._lock_session
    for drift in ("pending", "control", "snapshot", "owner"):
        def change_original_in_transaction(cur, session_id):
            if drift == "pending":
                cur.execute(f"UPDATE {h.tasks._session_table} SET metadata=jsonb_set(metadata,'{{pending_turn}}','{{}}') WHERE id=%s", (session_id,))
            elif drift == "control":
                cur.execute(f"UPDATE {h.tasks._session_table} SET metadata=jsonb_set(metadata,'{{control,is_resumable}}','false') WHERE id=%s", (session_id,))
            elif drift == "snapshot":
                cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} SET graph_state=graph_state || '{{\"foreign\":true}}'::jsonb WHERE id=%s", (snapshot.id,))
            else:
                cur.execute(f"UPDATE {runtime_owner_table(h.settings)} SET owner_epoch=owner_epoch+1 WHERE binding_id=%s", (h.binding.binding_id,))
            return lock_session(cur, session_id)

        with monkeypatch.context() as patch:
            patch.setattr(h.tasks, "_lock_session", change_original_in_transaction)
            with pytest.raises(TaskDeferred, match="framework_paused_expiry_requires_reconciliation"):
                await h.tasks.claim(task.id, worker_id="changed-pause-observer", expected_binding=h.binding)
        assert await h.tasks.get(task.id) == original
        assert await h.store.get_latest_snapshot(h.session_id) == snapshot
        assert await h.store.list_events(h.session_id, limit=None) == events

    write_event = h.tasks._event

    def fail_after_expiry_event(cur, row, event_type, payload):
        write_event(cur, row, event_type, payload)
        if event_type == "agent_task.recovery_required":
            raise ConnectionError("controlled pause expiry observation rollback")

    with monkeypatch.context() as patch:
        patch.setattr(h.tasks, "_event", fail_after_expiry_event)
        with pytest.raises(ConnectionError, match="pause expiry observation rollback"):
            await h.tasks.claim(task.id, worker_id="rollback-pause-observer", expected_binding=h.binding)
    assert await h.tasks.get(task.id) == original
    assert await h.store.list_events(h.session_id, limit=None) == events
    # The original Session lease was already expired before the drift probes.
    # Observe that same expiry; never renew or expire it a second time.
    expired = await h.tasks.claim(task.id, worker_id="expiry-observer", expected_binding=h.binding)
    assert expired.status == "recovery_required" and expired.attempt_no == task.attempt_no
    assert expired.error_code == "execution_owner_expired" and expired.attempt_id == task.attempt_id
    old_attempts = attempts(h, task.id)
    assert len(old_attempts) == 1 and old_attempts[0]["status"] == "recovery_required"
    paused = await h.store.get_session(h.session_id)
    assert paused.status.value == "paused" and paused.metadata["control"] == session.metadata["control"]
    assert paused.metadata["pending_turn"] == session.metadata["pending_turn"]
    assert not any(key.startswith("turn_lease_") for key in paused.metadata)
    assert await h.tasks.claim(task.id, worker_id="repeat-pause-observer", expected_binding=h.binding) == expired
    assert attempts(h, task.id) == old_attempts
    with pytest.raises(ContinuationLeaseLostError):
        await h.tasks.finish(task, status="paused", result_status="paused")
    # Observation is not settlement or successor admission. Neither the graph
    # nor an application finalizer may be re-entered under the expired owner.
    assert not [row for row in await h.tasks.list_session(h.session_id)
        if row.operation in {"approval_recover", "framework_reconcile"}]
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert await h.store.get_latest_snapshot(h.session_id) == snapshot
    assert await h.jobs.list_jobs(session_id=h.session_id) == jobs and await h.calls.snapshot(h.binding) == budget
    assert h.effects == effects
    current_events = await h.store.list_events(h.session_id, limit=None)
    assert len(current_events) == len(events)+1 and current_events[-1].type == "agent_task.recovery_required"
    assert current_events[-1].payload["execution_returned"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("sealed", [False, True])
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_expired_pause_without_application_commit_has_no_observation_grant(paused_application_material, sealed):
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_message_stages import message_stage_table, validate_message_stage
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from src.runtime.task_deferred import TaskDeferred
    from src.schemas.framework_approval import approval_value_hash

    h = paused_application_material
    task = h.pause_producer
    original = await h.tasks.get(task.id)
    # Normal execution now seals and commits the pause. Remove its proof to
    # exercise the original no-commit negative, including the legacy unsealed
    # format. Existing snapshot/event rows alone cannot grant observation.
    raw = h.stages.get(h.initial_task_id, h.session_id).model_dump(mode="json")
    raw["source_manifest"].pop("paused_projection_parts")
    if not sealed:
        raw["source_manifest"].pop("paused_runtime_result_asset")
    raw["schema_version"] = 40 if sealed else 39
    raw["source_sha256"] = approval_value_hash(raw["source_manifest"])
    missing_commit = validate_message_stage(raw)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {message_stage_table(h.settings)} SET record=%s::jsonb WHERE binding_id=%s",
            (missing_commit.model_dump_json(), h.binding.binding_id))
    if sealed:
        await FrameworkRuntimeResults(h.tasks).freeze_paused(task.runtime_owner,
            continuation=h.runtime._framework_approval_continuation,
            runtime_result=h.pause_original_result.restore(), assistant_message_id=h.pause_asset_values["assistant_message_id"],
            user_message=h.pause_asset_values["user_message"], verification_results=[])
    assert await h.store.renew_turn_execution(h.session_id, task.lease_token, 0)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    session = await h.store.get_session(h.session_id)
    events = await h.store.list_events(h.session_id, limit=None)
    with pytest.raises(TaskDeferred, match="framework_paused_expiry_requires_reconciliation" if sealed else "Session is paused"):
        await h.tasks.claim(task.id, worker_id="bare-material-pause-observer", expected_binding=h.binding)
    assert await h.tasks.get(task.id) == original
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert await h.store.get_session(h.session_id) == session
    assert await h.store.list_events(h.session_id, limit=None) == events


async def freeze_original_pause_application(h):
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults

    task, owner = h.pause_producer, h.pause_producer.runtime_owner
    return await FrameworkRuntimeResults(h.tasks).freeze_paused(owner,
        continuation=h.runtime._framework_approval_continuation,
        runtime_result=h.pause_original_result.restore(), assistant_message_id=h.pause_asset_values["assistant_message_id"],
        user_message=h.pause_asset_values["user_message"], verification_results=[])


async def commit_original_pause_application(h):
    from src.runtime.execution_context import framework_owner_scope

    task, owner = h.pause_producer, h.pause_producer.runtime_owner
    asset = await freeze_original_pause_application(h)
    with framework_owner_scope(owner):
        await h.pause_finalizer(session=await h.store.get_session(h.session_id),
            runtime_result=asset.runtime_result.restore(), assistant_message_id=asset.assistant_message_id,
            user_message_override=asset.user_message, turn_lease_token=task.lease_token,
            projection_owner=owner, projection_asset=asset)
    return asset


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [
    {"unprojected": True}, {"unprojected": True, "final_tool": True},
], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
    {"harness_options": {"pause_requests_enabled": True}, "project_scope": True},
], indirect=True)
async def test_committed_pause_recovery_only_settles_a_scoped_successor(paused_application_material, monkeypatch):
    from src.runtime.task_deferred import TaskDeferred
    from tests.test_framework_approval_recovery import expire, run_delivery
    from tests.test_framework_approval_settlement import forbid_execution
    from tests.test_framework_projected_settlement import attempts

    h = paused_application_material
    task = h.pause_producer
    await commit_original_pause_application(h)
    before = h.stages.get(h.initial_task_id, h.session_id)
    session = await h.store.get_session(h.session_id)
    original_pause_events = [event for event in await h.store.list_events(h.session_id, limit=None)
        if event.type == "turn.paused"]
    original_completion_events = [event for event in await h.store.list_events(h.session_id, limit=None)
        if event.type == "turn.completed"]
    assert original_pause_events
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    jobs, budget = await h.jobs.list_jobs(session_id=h.session_id), await h.calls.snapshot(h.binding)
    effects, requests = list(h.effects), list(h.adapter_requests)
    expired = await expire(h, task)
    original_attempts = attempts(h, task.id)
    candidates = await asyncio.gather(*(h.tasks.ensure_framework_reconciliation(task.id) for _ in range(3)))
    assert all(row is not None for row in candidates) and len({row.id for row in candidates}) == 1
    reconciler = candidates[0]
    forbid_execution(h, monkeypatch)
    await run_delivery(h, reconciler.id)
    reconciled = await h.tasks.get(reconciler.id)
    assert reconciled.status == "completed" and reconciled.result_status == "reconciled", reconciled.error_code
    proof = reconciled.result_payload["proof"]
    assert proof["schema_version"] == 4 and proof["scope"] == "paused_application_settlement"
    successor = await h.tasks.get(reconciled.result_payload["successor_task_id"])
    admitted = h.stages.get(h.initial_task_id, h.session_id)
    assert admitted.schema_version == 43 and admitted.phase == "runtime_submitted"
    assert admitted.source_manifest == before.source_manifest
    assert admitted.approval_paused_settlements[-1].task_id == successor.id
    assert not admitted.approval_settlements and not admitted.approval_finalizations
    with pytest.raises(TaskDeferred, match="message_stage_unavailable"):
        FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True, message_stage_max_version=42).require_message_stage_format(
            admitted.model_dump(mode="json"))
    await run_delivery(h, successor.id)
    settled = await h.tasks.get(successor.id)
    assert settled.status == settled.result_status == "paused", settled.error_code
    await run_delivery(h, successor.id)
    assert await h.tasks.get(successor.id) == settled
    assert await h.tasks.get(task.id) == expired and attempts(h, task.id) == original_attempts
    current = await h.store.get_session(h.session_id)
    assert current.status.value == "paused" and current.metadata["control"] == session.metadata["control"]
    assert current.metadata["pending_turn"] == session.metadata["pending_turn"]
    assert await h.store.get_latest_snapshot(h.session_id) == snapshot
    assert await h.jobs.list_jobs(session_id=h.session_id) == jobs and await h.calls.snapshot(h.binding) == budget
    assert h.effects == effects and h.adapter_requests == requests
    assert h.stages.get(h.initial_task_id, h.session_id).source_manifest == before.source_manifest
    events = await h.store.list_events(h.session_id, limit=None)
    assert [event for event in events if event.type == "turn.paused"] == original_pause_events
    assert [event for event in events if event.type == "turn.completed"] == original_completion_events
    assert len([event for event in events if event.type == "agent_task.paused" and event.payload["task_id"] == successor.id]) == 1
    assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_paused_settlement_repeated_expiry_preserves_every_predecessor(paused_application_material, monkeypatch):
    from tests.test_framework_approval_recovery import expire, run_delivery
    from tests.test_framework_approval_settlement import forbid_execution
    from tests.test_framework_projected_settlement import attempts

    h = paused_application_material
    await commit_original_pause_application(h)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    budget, jobs = await h.calls.snapshot(h.binding), await h.jobs.list_jobs(session_id=h.session_id)
    history = []
    current = h.pause_producer
    forbid_execution(h, monkeypatch)
    for number in range(3):
        expired = await expire(h, current)
        history.append((expired, attempts(h, expired.id)))
        assert (await h.store.get_session(h.session_id)).status.value == "paused"
        reconcile = await h.tasks.ensure_framework_reconciliation(current.id)
        assert reconcile is not None
        if number == 0:
            coordinator = await h.tasks.claim(reconcile.id, worker_id="lost-pause-reconciler", expected_binding=h.binding)
            await h.tasks.begin(coordinator, resource_id="lost-pause-reconciler", fencing_token=4)
            lost_coordinator = await expire(h, coordinator)
            history.append((lost_coordinator, attempts(h, lost_coordinator.id)))
            assert (await h.store.get_session(h.session_id)).status.value == "paused"
            reconcile = await h.tasks.ensure_framework_reconciliation(coordinator.id)
            assert reconcile is not None
        await run_delivery(h, reconcile.id)
        result = await h.tasks.get(reconcile.id)
        assert result.status == "completed", result.error_code
        successor = await h.tasks.get(result.result_payload["successor_task_id"])
        if number < 2:
            current = await h.tasks.claim(successor.id, worker_id="lost-pause-settlement", expected_binding=h.binding)
            await h.tasks.begin(current, resource_id="lost-pause-settlement", fencing_token=number+1)
        else:
            await run_delivery(h, successor.id)
            assert (await h.tasks.get(successor.id)).status == "paused"
    for original, original_attempts in history:
        assert await h.tasks.get(original.id) == original and attempts(h, original.id) == original_attempts
    saved = h.stages.get(h.initial_task_id, h.session_id)
    assert len(saved.approval_paused_settlements) == 3 and saved.source_manifest == stage.source_manifest
    assert await h.store.get_latest_snapshot(h.session_id) == snapshot
    assert await h.calls.snapshot(h.binding) == budget and await h.jobs.list_jobs(session_id=h.session_id) == jobs


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_paused_settlement_cannot_enter_native_or_application_writers(paused_application_material, monkeypatch):
    from pydantic import ValidationError
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
    from src.runtime.postgres_agent_task_store import AgentSubmissionConflict
    from src.runtime.task_deferred import TaskDeferred
    from src.schemas.framework_message_stage import FrameworkApprovalPausedSettlementProof, FrameworkApprovalSettlementProof
    from src.infrastructure.redis_task_queue import QueuedTask
    from tests.test_framework_approval_recovery import expire, run_delivery, outbox
    from tests.test_framework_projected_settlement import attempts

    h = paused_application_material
    await commit_original_pause_application(h)
    original = await expire(h, h.pause_producer)
    reconcile = await h.tasks.ensure_framework_reconciliation(original.id)
    await run_delivery(h, reconcile.id)
    reconciled = await h.tasks.get(reconcile.id)
    value = reconciled.result_payload["proof"]
    proof = FrameworkApprovalPausedSettlementProof.model_validate(value)
    for raw in (value, proof):
        with pytest.raises(ValidationError):
            FrameworkApprovalSettlementProof.model_validate(raw)
    successor = await h.tasks.get(reconciled.result_payload["successor_task_id"])
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True,
        message_stage_max_version=42))
    with pytest.raises(TaskDeferred, match="message_stage_unavailable"):
        await h.dispatcher.handle_v2(QueuedTask("old-pause-reader", outbox(h, successor.id)["payload"]), worker_id="reader42")
    assert await h.tasks.get(successor.id) == successor and attempts(h, successor.id) == []
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
    task = await h.tasks.claim(successor.id, worker_id="pause-no-execution", expected_binding=h.binding)
    await h.tasks.begin(task, resource_id="pause-no-execution", fencing_token=5)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    budget, jobs = await h.calls.snapshot(h.binding), await h.jobs.list_jobs(session_id=h.session_id)
    effects = list(h.effects)
    monitor = asyncio.create_task(asyncio.Event().wait())
    try:
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="settlement"):
            await h.sessions.execute_claimed_approval(task, ownership_monitor=monitor)
        with pytest.raises(FrameworkMessageStageRecoveryRequired):
            await FrameworkRuntimeResults(h.tasks).load(task.runtime_owner)
        with pytest.raises(FrameworkMessageStageRecoveryRequired):
            await FrameworkRuntimeResults(h.tasks).load_paused(task.runtime_owner,
                continuation=h.runtime._framework_approval_continuation)
        with pytest.raises(FrameworkMessageStageRecoveryRequired):
            await FrameworkRuntimeResults(h.tasks).freeze_paused(task.runtime_owner,
                continuation=h.runtime._framework_approval_continuation,
                runtime_result=h.pause_original_result.restore(), assistant_message_id=h.pause_asset_values["assistant_message_id"],
                user_message=h.pause_asset_values["user_message"], verification_results=[])
        with pytest.raises((AgentSubmissionConflict, FrameworkApprovalRecoveryRequired, FrameworkMessageStageRecoveryRequired)):
            await h.runtime._framework_approval_continuation.prepare(task.runtime_owner, task.reference_id, task.input["decision_id"])
        with pytest.raises(FrameworkApprovalRecoveryRequired, match="paused status and result"):
            await h.tasks.finish(task, status="completed", result_status="completed")
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert await h.store.get_latest_snapshot(h.session_id) == snapshot and h.effects == effects
    assert await h.calls.snapshot(h.binding) == budget and await h.jobs.list_jobs(session_id=h.session_id) == jobs
    await h.tasks.finish(task, status="paused", result_status="paused")
    assert await h.tasks.get(original.id) == original


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_paused_settlement_publication_and_finish_are_atomic(paused_application_material, monkeypatch):
    from src.runtime.postgres_runtime_owner import runtime_owner_table
    from src.runtime.store import ContinuationLeaseLostError
    from tests.test_framework_approval_recovery import expire
    from tests.test_framework_projected_settlement import attempts

    h = paused_application_material
    await commit_original_pause_application(h)
    await expire(h, h.pause_producer)
    reconcile = await h.tasks.ensure_framework_reconciliation(h.pause_producer.id)
    task = await h.tasks.claim(reconcile.id, worker_id="pause-atomic-publication", expected_binding=h.binding)
    await h.tasks.begin(task, resource_id="pause-atomic-publication", fencing_token=4)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    before_task = await h.tasks.get(task.id)
    before_session = await h.store.get_session(h.session_id)
    events = await h.store.list_events(h.session_id, limit=None)
    event = h.tasks._event

    def expire_after_publish(cur, row, name, payload):
        event(cur, row, name, payload)
        if name == "framework.approval_recover_queued":
            cur.execute(f"UPDATE {runtime_owner_table(h.settings)} SET expires_at=clock_timestamp()-INTERVAL '1 second' WHERE binding_id=%s", (h.binding.binding_id,))

    with monkeypatch.context() as patch:
        patch.setattr(h.tasks, "_event", expire_after_publish)
        with pytest.raises(ContinuationLeaseLostError):
            await h.runtime.reconcile_framework_task(task, tasks=h.tasks)
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert not await h.tasks.list_children(reconcile.id)
    assert await h.tasks.get(task.id) == before_task and await h.store.get_session(h.session_id) == before_session
    assert await h.store.list_events(h.session_id, limit=None) == events

    def fail_after_commit_event(cur, row, name, payload):
        event(cur, row, name, payload)
        if name in {"framework.recovery_succeeded", "agent_task.paused"}:
            raise ConnectionError("controlled paused settlement transaction rollback")

    with monkeypatch.context() as patch:
        patch.setattr(h.tasks, "_event", fail_after_commit_event)
        with pytest.raises(ConnectionError, match="paused settlement transaction rollback"):
            await h.runtime.reconcile_framework_task(task, tasks=h.tasks)
    assert not await h.tasks.list_children(reconcile.id)
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    successor = await h.runtime.reconcile_framework_task(task, tasks=h.tasks)
    task = await h.tasks.claim(successor.id, worker_id="pause-atomic-finish", expected_binding=h.binding)
    await h.tasks.begin(task, resource_id="pause-atomic-finish", fencing_token=5)
    session, before = await h.store.get_session(h.session_id), await h.tasks.get(task.id)
    old_attempts = attempts(h, task.id)
    with monkeypatch.context() as patch:
        patch.setattr(h.tasks, "_event", fail_after_commit_event)
        with pytest.raises(ConnectionError, match="paused settlement transaction rollback"):
            await h.tasks.finish(task, status="paused", result_status="paused")
    assert await h.tasks.get(task.id) == before and attempts(h, task.id) == old_attempts
    assert await h.store.get_session(h.session_id) == session
    await h.tasks.finish(task, status="paused", result_status="paused")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["admission", "claim", "finish"])
@pytest.mark.parametrize("changed", ["snapshot", "pending", "decision", "status", "issuance"])
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_paused_settlement_rechecks_original_facts_at_each_boundary(paused_application_material, boundary, changed):
    from pydantic import ValidationError
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from tests.test_framework_approval_recovery import expire, run_delivery
    from tests.test_framework_projected_settlement import attempts

    h = paused_application_material
    await commit_original_pause_application(h)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    original = await expire(h, h.pause_producer)
    original_attempts = attempts(h, original.id)
    if boundary != "admission":
        reconcile = await h.tasks.ensure_framework_reconciliation(original.id)
        await run_delivery(h, reconcile.id)
        result = await h.tasks.get(reconcile.id)
        successor = await h.tasks.get(result.result_payload["successor_task_id"])
        if boundary == "finish":
            task = await h.tasks.claim(successor.id, worker_id="pause-source-drift", expected_binding=h.binding)
            await h.tasks.begin(task, resource_id="pause-source-drift", fencing_token=6)
    budget, effects = await h.calls.snapshot(h.binding), list(h.effects)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        if changed == "snapshot":
            cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} SET graph_state=graph_state || '{{\"foreign\":true}}'::jsonb WHERE id=%s", (snapshot.id,))
        elif changed == "pending":
            cur.execute(f"UPDATE {h.tasks._session_table} SET metadata=jsonb_set(metadata,'{{pending_turn}}','{{}}') WHERE id=%s", (h.session_id,))
        elif changed == "decision":
            cur.execute(f"UPDATE {h.tasks._tasks}_decision SET decision_hash=%s WHERE decision_id=%s",
                ("0"*64, receipt(h, "A").decision_id))
        elif changed == "status":
            cur.execute(f"UPDATE {h.tasks._session_table} SET status='completed' WHERE id=%s", (h.session_id,))
        elif boundary == "admission":
            cur.execute(f"UPDATE {h.tasks._tasks} SET input_hash=%s WHERE id=%s", ("0"*64, original.id))
        else:
            cur.execute(f"UPDATE {h.tasks._tasks} SET result_payload=result_payload-'proof' WHERE id=%s", (reconcile.id,))
        assert cur.rowcount == 1
    if boundary == "admission":
        assert await h.tasks.ensure_framework_reconciliation(original.id) is None
        assert not [row for row in await h.tasks.list_session(h.session_id) if row.operation == "framework_reconcile"]
    elif boundary == "claim":
        rejected = await h.tasks.claim(successor.id, worker_id="changed-paused-source", expected_binding=h.binding)
        assert rejected.status == "recovery_required" and rejected.attempt_id is None
    else:
        with pytest.raises((FrameworkApprovalRecoveryRequired, FrameworkMessageStageRecoveryRequired, ValidationError)):
            await h.tasks.finish(task, status="paused", result_status="paused")
        assert (await h.tasks.get(task.id)).status == "running"
    assert await h.tasks.get(original.id) == original and attempts(h, original.id) == original_attempts
    assert h.effects == effects and await h.calls.snapshot(h.binding) == budget


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
@pytest.mark.parametrize("sealed_only", [False, True])
async def test_cold_workers_reconcile_and_settle_original_pause_without_execution(paused_application_material, sealed_only):
    from tests.framework_worker_diagnostics import framework_worker_process
    from tests.test_framework_approval_recovery import expire

    h = paused_application_material
    if sealed_only:
        asset = await freeze_original_pause_application(h)
    else:
        asset = await commit_original_pause_application(h)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    session = await h.store.get_session(h.session_id)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    budget, jobs = await h.calls.snapshot(h.binding), await h.jobs.list_jobs(session_id=h.session_id)
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:cold-paused-settlement:v2"
    queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
        group="control-v2", client=h.redis)
    await queue.connect()
    original = await expire(h, h.pause_producer)
    reconciler = await h.tasks.ensure_framework_reconciliation(original.id)
    processes = []

    async def cold():
        assert await h.outbox.relay_once(queue) == 1
        process = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, "none", "finalize" if sealed_only else "settle", h.worker_tool_key))
        processes.append(process)
        process.start()
        await asyncio.to_thread(process.join, 60)
        assert not process.is_alive() and process.exitcode == 0, [
            (row.operation, row.status, row.error_code) for row in await h.tasks.list_session(h.session_id)]

    try:
        await cold()
        result = await h.tasks.get(reconciler.id)
        assert result.status == "completed", result.error_code
        successor_id = result.result_payload["successor_task_id"]
        await cold()
        successor = await h.tasks.get(successor_id)
        assert successor.status == successor.result_status == "paused", successor.error_code
        assert await h.tasks.get(original.id) == original
        saved = h.stages.get(h.initial_task_id, h.session_id)
        assert saved.source_manifest["paused_runtime_result_asset"] == stage.source_manifest["paused_runtime_result_asset"]
        if not sealed_only:
            assert saved.source_manifest == stage.source_manifest
        current = await h.store.get_session(h.session_id)
        assert current.status.value == "paused" and current.metadata["pending_turn"] == asset.runtime_result.pending_turn
        if not sealed_only:
            assert current.metadata["control"] == session.metadata["control"]
        actual = await h.store.get_latest_snapshot(h.session_id)
        assert actual.model_dump(mode="json") == asset.runtime_result.snapshot.model_dump(mode="json")
        if snapshot is not None:
            assert actual == snapshot
        assert await h.calls.snapshot(h.binding) == budget and await h.jobs.list_jobs(session_id=h.session_id) == jobs
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None
        assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
    finally:
        for process in processes:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 5)
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("point", ["asset", "snapshot"])
@pytest.mark.parametrize("paused_application_material", [
    {"unprojected": True}, {"unprojected": True, "final_tool": True},
], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_partial_pause_result_only_finalizes_original_material(paused_application_material, monkeypatch, point):
    from src.runtime.execution_context import framework_owner_scope
    from tests.test_framework_approval_recovery import expire, run_delivery
    from tests.test_framework_projected_settlement import attempts

    h = paused_application_material
    asset = await freeze_original_pause_application(h)
    task = h.pause_producer
    if point == "snapshot":
        async def fail_before_session_transaction(*args, **kwargs):
            raise ConnectionError("controlled original pause partial projection")

        with framework_owner_scope(task.runtime_owner), monkeypatch.context() as patch:
            patch.setattr(h.store, "save_session_with_events", fail_before_session_transaction)
            with pytest.raises(ConnectionError, match="original pause partial projection"):
                await h.pause_finalizer(session=await h.store.get_session(h.session_id),
                    runtime_result=asset.runtime_result.restore(), assistant_message_id=asset.assistant_message_id,
                    user_message_override=asset.user_message, turn_lease_token=task.lease_token,
                    projection_owner=task.runtime_owner, projection_asset=asset)
    original_snapshot = await h.store.get_latest_snapshot(h.session_id)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    jobs, budget = await h.jobs.list_jobs(session_id=h.session_id), await h.calls.snapshot(h.binding)
    effects, requests = list(h.effects), list(h.adapter_requests)
    expired = await expire(h, task)
    original_attempts = attempts(h, task.id)

    def forbidden(*args, **kwargs):
        raise AssertionError("Paused result recovery cannot execute graph/model/tool/Verification/orchestration")

    for target, name in ((h.runtime, "execute_turn"), (h.runtime, "resume_framework_approval"),
        (h.runtime._deep_agent_bound_runtime_adapter, "execute"),
        (h.runtime._deep_agent_bound_runtime_adapter, "_model_resolver"),
        (h.runtime._tool_runtime_service, "record_from_job"),
        (h.sessions._input_orchestrator_service, "orchestrate_async"),
        (h.sessions._verification_service, "build_results")):
        monkeypatch.setattr(target, name, forbidden)
    finalizer_calls = []

    async def original_finalizer(**kwargs):
        finalizer_calls.append(kwargs["projection_asset"].asset_sha256)
        return await h.pause_finalizer(**kwargs)

    monkeypatch.setattr(h.sessions, "_finalize_runtime_result", original_finalizer)
    reconciler = await h.tasks.ensure_framework_reconciliation(task.id)
    assert reconciler is not None, "Sealed original pause material must admit finalization-only recovery"
    from src.infrastructure.redis_task_queue import QueuedTask
    from src.runtime.task_deferred import TaskDeferred
    from tests.test_framework_approval_recovery import outbox

    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True,
        message_stage_max_version=43))
    with pytest.raises(TaskDeferred, match="message_stage_unavailable"):
        await h.dispatcher.handle_v2(QueuedTask("old-partial-pause-reader", outbox(h, reconciler.id)["payload"]), worker_id="reader43")
    assert await h.tasks.get(reconciler.id) == reconciler and attempts(h, reconciler.id) == []
    await run_delivery(h, reconciler.id)
    reconciled = await h.tasks.get(reconciler.id)
    assert reconciled.status == "completed", reconciled.error_code
    assert reconciled.result_payload["proof"]["scope"] == "paused_application_finalization"
    from src.schemas.framework_message_stage import FrameworkApprovalPausedFinalizationProof, FrameworkApprovalFinalizationProof
    from pydantic import ValidationError

    scoped_proof = FrameworkApprovalPausedFinalizationProof.model_validate(reconciled.result_payload["proof"])
    for raw in (scoped_proof, scoped_proof.model_dump(mode="json")):
        with pytest.raises(ValidationError):
            FrameworkApprovalFinalizationProof.model_validate(raw)
    successor_id = reconciled.result_payload["successor_task_id"]
    await run_delivery(h, successor_id)
    successor = await h.tasks.get(successor_id)
    assert successor.status == successor.result_status == "paused", successor.error_code
    saved = h.stages.get(h.initial_task_id, h.session_id)
    assert saved.schema_version == 44 and saved.phase == "runtime_submitted"
    assert saved.source_manifest["paused_runtime_result_asset"] == stage.source_manifest["paused_runtime_result_asset"]
    assert "runtime_result_asset" not in saved.source_manifest and "application_projection_commit" not in saved.source_manifest
    assert len(saved.approval_paused_finalizations) == 1 and not saved.approval_finalizations
    proof = saved.source_manifest["paused_projection_parts"]["application_projection_commit"]
    assert (proof["task_id"], proof["attempt_id"]) == (successor.id, successor.attempt_id)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    assert snapshot.model_dump(mode="json") == asset.runtime_result.snapshot.model_dump(mode="json")
    if original_snapshot is not None:
        retained = {item.id: item for item in await h.store.list_snapshots(h.session_id)}
        assert retained[original_snapshot.id] == original_snapshot
        if point == "snapshot":
            assert snapshot == original_snapshot
    session = await h.store.get_session(h.session_id)
    assert session.status.value == "paused" and session.metadata["pending_turn"] == asset.runtime_result.pending_turn
    assert await h.tasks.get(task.id) == expired and attempts(h, task.id) == original_attempts
    assert await h.jobs.list_jobs(session_id=h.session_id) == jobs and await h.calls.snapshot(h.binding) == budget
    assert h.effects == effects and h.adapter_requests == requests and finalizer_calls == [asset.asset_sha256]
    events = await h.store.list_events(h.session_id, limit=None)
    await run_delivery(h, successor.id)
    assert await h.tasks.get(successor.id) == successor
    assert h.stages.get(h.initial_task_id, h.session_id) == saved
    assert await h.store.list_events(h.session_id, limit=None) == events and finalizer_calls == [asset.asset_sha256]
    assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_pause_finalizer_reuses_committed_result_without_finalizer_retry(paused_application_material, monkeypatch):
    from tests.test_framework_approval_recovery import expire, run_delivery

    h = paused_application_material
    await freeze_original_pause_application(h)
    original = await expire(h, h.pause_producer)
    reconcile = await h.tasks.ensure_framework_reconciliation(original.id)
    await run_delivery(h, reconcile.id)
    result = await h.tasks.get(reconcile.id)
    task = await h.tasks.claim(result.result_payload["successor_task_id"], worker_id="pause-ack-only", expected_binding=h.binding)
    await h.tasks.begin(task, resource_id="pause-ack-only", fencing_token=7)
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    before = h.stages.get(h.initial_task_id, h.session_id)
    with pytest.raises(FrameworkMessageStageRecoveryRequired):
        await FrameworkRuntimeResults(h.tasks).freeze_paused(task.runtime_owner,
            continuation=h.runtime._framework_approval_continuation,
            runtime_result=h.pause_original_result.restore(), assistant_message_id=h.pause_asset_values["assistant_message_id"],
            user_message=h.pause_asset_values["user_message"], verification_results=[])
    assert h.stages.get(h.initial_task_id, h.session_id) == before
    monitor = asyncio.create_task(asyncio.Event().wait())

    async def fail_after_commit(**kwargs):
        await h.pause_finalizer(**kwargs)
        raise ConnectionError("controlled original pause application commit lost ACK")

    def forbidden(*args, **kwargs):
        raise AssertionError("Committed pause finalizer retry must be ACK-only")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(h.sessions, "_finalize_runtime_result", fail_after_commit)
            with pytest.raises(ConnectionError, match="pause application commit lost ACK"):
                await h.sessions.execute_claimed_approval(task, ownership_monitor=monitor)
        stage = h.stages.get(h.initial_task_id, h.session_id)
        proof = stage.source_manifest["paused_projection_parts"]["application_projection_commit"]
        assert proof["task_id"] == task.id
        from src.infrastructure.postgres_runtime import postgres_connect
        from src.runtime.framework_application_projection import require_paused_application_commit
        from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired

        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            try:
                cur.execute(f"UPDATE {h.tasks._tasks} SET result_payload=result_payload-'proof' WHERE id=%s", (reconcile.id,))
                locked_session = h.tasks._lock_session(cur, h.session_id)
                with pytest.raises(FrameworkApprovalRecoveryRequired, match="durable reconciliation proof"):
                    require_paused_application_commit(cur, h.settings, locked_session, h.binding, stage)
            finally:
                conn.rollback()
        snapshot = await h.store.get_latest_snapshot(h.session_id)
        events = await h.store.list_events(h.session_id, limit=None)
        budget, jobs = await h.calls.snapshot(h.binding), await h.jobs.list_jobs(session_id=h.session_id)
        with monkeypatch.context() as patch:
            for target, name in ((h.sessions, "_finalize_runtime_result"), (h.runtime, "resume_framework_approval"),
                (h.runtime, "execute_turn"), (h.sessions._verification_service, "build_results")):
                patch.setattr(target, name, forbidden)
            response = await h.sessions.execute_claimed_approval(task, ownership_monitor=monitor)
        assert response.session.status.value == "paused" and response.output.id == snapshot.id
        assert h.stages.get(h.initial_task_id, h.session_id) == stage
        assert await h.store.get_latest_snapshot(h.session_id) == snapshot
        assert await h.store.list_events(h.session_id, limit=None) == events
        assert await h.calls.snapshot(h.binding) == budget and await h.jobs.list_jobs(session_id=h.session_id) == jobs
        await h.tasks.finish(task, status="paused", result_status="paused")
        assert await h.tasks.get(original.id) == original
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["input_hash", "bare_pause_event"])
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_partial_pause_admission_rejects_unproven_original_facts(paused_application_material, changed):
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.schemas.session import ExecutionEvent
    from tests.test_framework_approval_recovery import expire

    h = paused_application_material
    asset = await freeze_original_pause_application(h)
    original = await expire(h, h.pause_producer)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    if changed == "input_hash":
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.tasks._tasks} SET input_hash=%s WHERE id=%s", ("0"*64, original.id))
        original = await h.tasks.get(original.id)
    else:
        await h.store.append_event(h.session_id, ExecutionEvent(id=asset.event_id("turn.paused"),
            session_id=h.session_id, type="turn.paused", timestamp=asset.projection_at,
            payload={"turn_id":h.binding.turn_id, "session_status":"paused"}))
    events = await h.store.list_events(h.session_id, limit=None)
    assert await h.tasks.ensure_framework_reconciliation(original.id) is None
    assert await h.tasks.get(original.id) == original
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert await h.store.list_events(h.session_id, limit=None) == events
    assert not [row for row in await h.tasks.list_session(h.session_id) if row.operation == "framework_reconcile"]


@pytest.mark.asyncio
@pytest.mark.parametrize("after_commit", [False, True])
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_pause_finalizer_expiry_uses_only_the_remaining_application_port(paused_application_material, monkeypatch, after_commit):
    from tests.test_framework_approval_recovery import expire, run_delivery
    from tests.test_framework_projected_settlement import attempts
    from src.runtime.store import ContinuationLeaseLostError

    h = paused_application_material
    asset = await freeze_original_pause_application(h)
    original = await expire(h, h.pause_producer)
    reconcile = await h.tasks.ensure_framework_reconciliation(original.id)
    await run_delivery(h, reconcile.id)
    result = await h.tasks.get(reconcile.id)
    task = await h.tasks.claim(result.result_payload["successor_task_id"], worker_id="lost-pause-finalizer", expected_binding=h.binding)
    await h.tasks.begin(task, resource_id="lost-pause-finalizer", fencing_token=8)
    snapshot = None
    async def fail_after_original_commit(**kwargs):
        await h.pause_finalizer(**kwargs)
        raise ConnectionError("controlled pause finalizer loses application ACK")

    async def fail_before_finalizer_commit(*args, **kwargs):
        raise ConnectionError("controlled pause finalizer loses application ACK")

    monitor = asyncio.create_task(asyncio.Event().wait())
    try:
        with monkeypatch.context() as patch:
            if after_commit:
                patch.setattr(h.sessions, "_finalize_runtime_result", fail_after_original_commit)
            else:
                patch.setattr(h.sessions, "_finalize_runtime_result", h.pause_finalizer)
                patch.setattr(h.store, "save_session_with_events", fail_before_finalizer_commit)
            with pytest.raises(ConnectionError, match="loses application ACK"):
                await h.sessions.execute_claimed_approval(task, ownership_monitor=monitor)
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    assert snapshot is not None, "The expired finalizer must leave its actual persisted application projection"
    old = await expire(h, task)
    old_attempts = attempts(h, task.id)
    budget, jobs = await h.calls.snapshot(h.binding), await h.jobs.list_jobs(session_id=h.session_id)
    effects = list(h.effects)

    def forbidden(*args, **kwargs):
        raise AssertionError("Pause finalization expiry cannot replay native graph or an already committed finalizer")

    for target, name in ((h.runtime, "execute_turn"), (h.runtime, "resume_framework_approval"),
        (h.sessions._verification_service, "build_results")):
        monkeypatch.setattr(target, name, forbidden)
    finalizers = []

    async def finalize_original(**kwargs):
        finalizers.append(kwargs["projection_asset"].asset_sha256)
        return await h.pause_finalizer(**kwargs)

    monkeypatch.setattr(h.sessions, "_finalize_runtime_result", forbidden if after_commit else finalize_original)
    retry = await h.tasks.ensure_framework_reconciliation(old.id)
    assert retry is not None
    await run_delivery(h, retry.id)
    retried = await h.tasks.get(retry.id)
    assert retried.status == "completed", retried.error_code
    assert retried.result_payload["proof"]["scope"] == ("paused_application_settlement" if after_commit else "paused_application_finalization")
    successor_id = retried.result_payload["successor_task_id"]
    await run_delivery(h, successor_id)
    successor = await h.tasks.get(successor_id)
    assert successor.status == successor.result_status == "paused", successor.error_code
    assert finalizers == ([] if after_commit else [asset.asset_sha256])
    assert await h.tasks.get(original.id) == original and await h.tasks.get(old.id) == old
    assert attempts(h, task.id) == old_attempts
    assert await h.calls.snapshot(h.binding) == budget and await h.jobs.list_jobs(session_id=h.session_id) == jobs
    assert h.effects == effects
    current = await h.store.get_latest_snapshot(h.session_id)
    assert current.model_dump(mode="json") == asset.runtime_result.snapshot.model_dump(mode="json")
    if snapshot is not None:
        assert current == snapshot
    with pytest.raises(ContinuationLeaseLostError):
        await h.tasks.finish(task, status="paused", result_status="paused")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["claim", "load"])
@pytest.mark.parametrize("changed", ["input", "snapshot", "issuance"])
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_partial_pause_finalizer_rechecks_originals_before_write(paused_application_material, boundary, changed):
    from pydantic import ValidationError
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults
    from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from tests.test_framework_approval_recovery import expire, run_delivery

    h = paused_application_material
    asset = await freeze_original_pause_application(h)
    original = await expire(h, h.pause_producer)
    reconcile = await h.tasks.ensure_framework_reconciliation(original.id)
    await run_delivery(h, reconcile.id)
    result = await h.tasks.get(reconcile.id)
    successor_id = result.result_payload["successor_task_id"]
    if boundary == "load":
        task = await h.tasks.claim(successor_id, worker_id="partial-pause-drift", expected_binding=h.binding)
        await h.tasks.begin(task, resource_id="partial-pause-drift", fencing_token=9)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        if changed == "input":
            cur.execute(f"UPDATE {h.tasks._tasks} SET input_hash=%s WHERE id=%s", ("0"*64, original.id))
        elif changed == "issuance":
            cur.execute(f"UPDATE {h.tasks._tasks} SET result_payload=result_payload-'proof' WHERE id=%s", (reconcile.id,))
        else:
            raw = asset.runtime_result.snapshot.model_dump(mode="json")
            raw["graph_state"]["foreign"] = True
            # A conflicting row with the reserved ID and no paired receipt
            # cannot be overwritten just because a finalizer was admitted.
            cur.execute(f"INSERT INTO {h.settings.database.postgres_snapshot_table} (id,session_id,version,stage,created_at,graph_state) "
                "VALUES (%s,%s,%s,%s,%s,%s::jsonb)", (raw["id"],h.session_id,raw["version"],raw["stage"],raw["created_at"],json.dumps(raw["graph_state"])))
    original = await h.tasks.get(original.id)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    events = await h.store.list_events(h.session_id, limit=None)
    if boundary == "claim":
        rejected = await h.tasks.claim(successor_id, worker_id="reject-changed-partial", expected_binding=h.binding)
        assert rejected.status == "recovery_required" and rejected.attempt_id is None
    else:
        with pytest.raises((FrameworkApprovalRecoveryRequired, FrameworkMessageStageRecoveryRequired, ValidationError)):
            await FrameworkRuntimeResults(h.tasks).load_paused(task.runtime_owner,
                continuation=h.runtime._framework_approval_continuation)
        assert (await h.tasks.get(task.id)).status == "running"
    assert await h.tasks.get(original.id) == original and h.stages.get(h.initial_task_id, h.session_id) == stage
    after_events = await h.store.list_events(h.session_id, limit=None)
    assert not [event for event in after_events[len(events):] if event.type in {"snapshot.saved", "turn.paused"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("paused_application_material", [{"unprojected": True}], indirect=True)
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_partial_pause_admission_and_publication_rollback_their_grants(paused_application_material, monkeypatch):
    from src.runtime.framework_approval_recovery import FrameworkApprovalRecovery
    from src.runtime.postgres_runtime_owner import runtime_owner_table
    from src.runtime.store import ContinuationLeaseLostError
    from tests.test_framework_approval_recovery import expire

    h = paused_application_material
    await freeze_original_pause_application(h)
    original = await expire(h, h.pause_producer)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    events = await h.store.list_events(h.session_id, limit=None)
    publish = FrameworkApprovalRecovery._publish

    def fail_after_original_publish(*args, **kwargs):
        publish(*args, **kwargs)
        raise ConnectionError("controlled partial pause grant publication rollback")

    with monkeypatch.context() as patch:
        patch.setattr(FrameworkApprovalRecovery, "_publish", fail_after_original_publish)
        with pytest.raises(ConnectionError, match="grant publication rollback"):
            await h.tasks.ensure_framework_reconciliation(original.id)
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert await h.store.list_events(h.session_id, limit=None) == events
    assert not [row for row in await h.tasks.list_session(h.session_id) if row.operation == "framework_reconcile"]
    reconcile = await h.tasks.ensure_framework_reconciliation(original.id)
    task = await h.tasks.claim(reconcile.id, worker_id="partial-pause-atomic", expected_binding=h.binding)
    await h.tasks.begin(task, resource_id="partial-pause-atomic", fencing_token=10)
    before = h.stages.get(h.initial_task_id, h.session_id)
    events = await h.store.list_events(h.session_id, limit=None)
    session = await h.store.get_session(h.session_id)
    original_event = h.tasks._event

    def lose_owner_after_successor_publish(cur, row, name, payload):
        original_event(cur, row, name, payload)
        if name == "framework.approval_recover_queued":
            cur.execute(f"UPDATE {runtime_owner_table(h.settings)} SET expires_at=clock_timestamp()-INTERVAL '1 second' WHERE binding_id=%s", (h.binding.binding_id,))

    with monkeypatch.context() as patch:
        patch.setattr(h.tasks, "_event", lose_owner_after_successor_publish)
        with pytest.raises(ContinuationLeaseLostError):
            await h.runtime.reconcile_framework_task(task, tasks=h.tasks)
    assert not await h.tasks.list_children(reconcile.id)
    assert h.stages.get(h.initial_task_id, h.session_id) == before
    assert await h.store.get_session(h.session_id) == session
    assert await h.store.list_events(h.session_id, limit=None) == events
    assert await h.tasks.get(original.id) == original
    successor = await h.runtime.reconcile_framework_task(task, tasks=h.tasks)
    assert successor.input["recovery_proof"]["scope"] == "paused_application_finalization"


@pytest.mark.asyncio
@pytest.mark.parametrize("kill_point", ["after_applied", "after_snapshot", "after_application_commit"])
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_approval_checkpoint_pause_survives_original_worker_kill(prepared_approval_runtime, kill_point):
    from src.schemas.session import ApprovalDecisionRequest
    from tests.framework_worker_diagnostics import framework_worker_process, native_pause_resume_worker_process
    from tests.test_framework_approval_recovery import expire, run_delivery
    from tests.test_framework_partial_projection_recovery import reap_dead_worker_resources

    h = prepared_approval_runtime
    h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": True})
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:pause-kill:v2"
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
    app = FastAPI()
    app.state.session_service, app.state.agent_task_dispatcher, app.state.settings = h.sessions, h.dispatcher, h.settings
    app.include_router(router)
    queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
        group="control-v2", client=h.redis)
    await queue.connect()
    processes = []

    async def worker(pause_at="none"):
        assert await h.outbox.relay_once(queue) == 1
        process = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
            args=(h.settings, h.prefix, h.binding, pause_at, None, h.worker_tool_key))
        processes.append(process)
        process.start()
        return process

    async def finished(process):
        await asyncio.to_thread(process.join, 60)
        assert not process.is_alive() and process.exitcode == 0, [
            (task.operation, task.status, task.error_code) for task in await h.tasks.list_session(h.session_id)]

    try:
        budget = await h.calls.snapshot(h.binding)
        sibling = await h.jobs.get_job(h.proposals["B"].job.id)
        accepted = await h.dispatcher.submit_approval(h.session_id, h.proposals["A"].approval.id,
            ApprovalDecisionRequest(decision="approved"))
        process = await worker("pause_" + kill_point)
        reached = await wait_gate(h.redis, f"{h.prefix}:pause-inflight:entered", 45, process=process)
        assert reached[1] == "tool-running"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{h.session_id}/pause", json={
                "reason": "durable pause before original Worker dies", "source": "test"})
            assert response.status_code == 200 and response.json()["control_state"] == "pause_requested", response.text
            await h.redis.rpush(f"{h.prefix}:pause-inflight:release", "finish-tool")
            reached = await wait_gate(h.redis, f"{h.prefix}:control:entered", 30, process=process)
            assert reached[1] == kill_point
            original_receipt = receipt(h, "A")
            assert original_receipt.applied_at is not None and receipt(h, "B") is None
            native_messages = json.loads(await h.redis.get(f"{h.prefix}:pause-native-oracle"))
            original_snapshot = None
            if kill_point != "after_applied":
                original_snapshot = await h.store.get_latest_snapshot(h.session_id)
                assert original_snapshot.stage == "paused"
            if kill_point == "after_application_commit":
                assert (await h.store.get_session(h.session_id)).status.value == "paused"
            process.terminate()
            await asyncio.to_thread(process.join, 15)
            assert not process.is_alive() and process.exitcode != 0
            original = await expire(h, await h.tasks.get(accepted.task.id))
            assert original.pause_requested
            await reap_dead_worker_resources(h)
            await run_delivery(h, original.id)
            await finished(await worker())  # Existing reconciliation publishes the one successor.
            reconciler = next(task for task in await h.tasks.list_session(h.session_id)
                if task.operation == "framework_reconcile")
            assert reconciler.status == "completed" and reconciler.result_payload is not None, {
                "status": reconciler.status, "error_code": reconciler.error_code}
            successor_id = reconciler.result_payload["successor_task_id"]
            queued_successor = await h.tasks.get(successor_id)
            assert queued_successor.pause_requested and queued_successor.pause_reason == original.pause_reason
            assert not reconciler.pause_requested
            assert (await h.store.get_session(h.session_id)).metadata["control"]["control_state"] == (
                "paused" if kill_point == "after_application_commit" else "pause_requested")
            await finished(await worker())
            successor = await h.tasks.get(successor_id)
            assert successor.status == "paused" and successor.result_status == "paused"
            snapshot = await h.store.get_latest_snapshot(h.session_id)
            if original_snapshot is not None:
                assert snapshot == original_snapshot, "Recovery must preserve the original persisted pause snapshot"
            pause = snapshot.graph_state["pending_turn"]["native_pause"]
            assert pause["schema_version"] == 2 and pause["boundary"] == "waiting_approval"
            assert pause["reason"] == original.pause_reason
            assert snapshot.graph_state["framework_messages"] == native_messages
            assert receipt(h, "A") == original_receipt and receipt(h, "B") is None
            assert await h.jobs.get_job(sibling.id) == sibling
            assert await h.calls.snapshot(h.binding) == budget
            assert await h.redis.get(f"{h.prefix}:framework-effects") == "1"
            assert await h.tasks.get(original.id) == original
            assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
            from src.runtime.postgres_agent_task_store import AgentSubmissionConflict

            with pytest.raises(AgentSubmissionConflict, match="active framework Turn"):
                await h.dispatcher.submit_approval(h.session_id, h.proposals["B"].approval.id,
                    ApprovalDecisionRequest(decision="approved"))

            # The resume helper owns another consumer group. Give it the new
            # resume stream, as in the existing cold-pause lifecycle tests, so
            # its first delivery cannot be an older already settled command.
            await queue.close()
            h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:pause-kill-resume:v2"
            queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
                group="cross-process-native-resume", client=h.redis)
            await queue.connect()
            resumed = await client.post(f"/sessions/{h.session_id}/resume", json={"client_request_id": "killed-pause-resume"})
            assert resumed.status_code == 202, resumed.text
            from src.infrastructure.postgres_runtime import postgres_connect
            from src.runtime.postgres_runtime_owner import lock_owner_row

            producer_id = h.stages.get(h.initial_task_id, h.session_id).source_manifest["paused_runtime_result_asset"]["task_id"]
            for drift in ("issuance", "producer_attempt", "producer_status"):
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    try:
                        locked_session = h.tasks._lock_session(cur, h.session_id)
                        locked_owner = lock_owner_row(cur, h.settings, h.binding)
                        cur.execute(f"SELECT * FROM {h.tasks._tasks} WHERE id=%s FOR UPDATE",
                            (resumed.json()["task"]["id"],))
                        queued_resume = cur.fetchone()
                        if drift == "issuance":
                            cur.execute(f"UPDATE {h.tasks._tasks} SET result_payload=%s::jsonb WHERE id=%s",
                                (json.dumps({"successor_task_id": "foreign", "proof": {}}), reconciler.id))
                            reason = "durable reconciliation proof"
                        elif drift == "producer_attempt":
                            cur.execute(f"UPDATE {h.tasks._tasks} SET attempt_id=%s WHERE id=%s",
                                ("foreign-producer-attempt", producer_id))
                            reason = "requires reconciliation before claim"
                        else:
                            cur.execute(f"UPDATE {h.tasks._tasks} SET status='running' WHERE id=%s", (producer_id,))
                            reason = "requires reconciliation before claim"
                        with pytest.raises(AgentSubmissionConflict, match=reason):
                            h.tasks._assert_framework_pause_resume_claim(cur, locked_session, queued_resume,
                                h.binding, locked_owner)
                    finally:
                        conn.rollback()
            assert await h.outbox.relay_once(queue) == 1
            result_key = f"{h.prefix}:killed-pause-resume-result"
            process = multiprocessing.get_context("spawn").Process(target=native_pause_resume_worker_process,
                args=(h.settings, h.prefix, h.binding, result_key, None, False, None, False, None, False, h.worker_tool_key))
            processes.append(process)
            process.start()
            await finished(process)
            assert json.loads(await h.redis.get(result_key)) == {"processed": 1, "model_calls": 0}
            resumed_task = await h.tasks.get(resumed.json()["task"]["id"])
            assert resumed_task.status == "completed" and resumed_task.result_status == "waiting_approval", {
                "status": resumed_task.status, "result_status": resumed_task.result_status,
                "error_code": resumed_task.error_code}
            assert (await h.store.get_latest_snapshot(h.session_id)).graph_state["framework_messages"] == native_messages
            assert await h.jobs.get_job(sibling.id) == sibling and receipt(h, "B") is None
            assert await h.redis.get(f"{h.prefix}:framework-effects") == "1"
    finally:
        await h.redis.rpush(f"{h.prefix}:pause-inflight:release", "cleanup")
        await h.redis.rpush(f"{h.prefix}:control:release", "cleanup")
        for process in processes:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
            process.close()
        await queue.close()


async def _pause_tool_output(handle, arguments, context, with_attachment):
    output = await handle(arguments, context)
    if with_attachment:
        return {**output, "artifacts": [{"type": "cli_transcript", "label": "result.json", "content": "{}"}]}
    return output


def _published_attachment(session):
    attached = []
    for item in session.messages:
        if item.metadata.get("tool_call_id"):
            urls = json.loads(item.content.split("\n\n", 1)[1]).get("download_urls")
            if urls:
                attached.append((item, urls))
    (message, [descriptor]), = attached
    assert descriptor["label"] == "result.json"
    return message


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}, "ordinary_before_approval": True,
        "transcript_lifecycle": True},
], indirect=True)
@pytest.mark.parametrize("boundary", ["waiting_approval", "before_model", "kill_before_asset"])
async def test_pause_keeps_prior_ordinary_original_through_resume(
    prepared_approval_runtime, monkeypatch, caplog, boundary,
):
    h = prepared_approval_runtime
    job_id, = h.ordinary_jobs
    original = await h.jobs.get_job(job_id)
    published = _published_attachment(await h.store.get_session(h.session_id))
    assert published.metadata["ordinal"] == 1 and original.artifact_count == 1
    await _resume_with_prior_tool(h, monkeypatch, caplog, boundary)
    assert h.ordinary_jobs == [job_id] and await h.jobs.get_job(job_id) == original
    assert _published_attachment(await h.store.get_session(h.session_id)) == published


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}, "ordinary_before_approval": True,
        "refuse_ordinary": True, "transcript_lifecycle": True},
], indirect=True)
@pytest.mark.parametrize("boundary", ["waiting_approval", "before_model", "kill_before_asset"])
async def test_pause_keeps_jobless_refusal_through_resume(prepared_approval_runtime, monkeypatch, caplog, boundary):
    h = prepared_approval_runtime
    session = await h.store.get_session(h.session_id)
    published, = [item for item in session.messages if item.metadata.get("tool_key") == "inspect_readonly"]
    assert published.metadata["ordinal"] == 1 and published.metadata["status"] == "denied"
    call_id = published.metadata["tool_call_id"]
    events = [item for item in await h.store.list_events(h.session_id) if item.payload.get("call_id") == call_id]
    assert [item.type for item in events] == ["tool.execution_requested", "tool.execution_denied"]
    assert events[-1].payload["tool_job_id"] is None and h.ordinary_jobs == []
    await _resume_with_prior_tool(h, monkeypatch, caplog, boundary)
    session = await h.store.get_session(h.session_id)
    assert [item for item in session.messages if item.metadata.get("tool_key") == "inspect_readonly"] == [published]
    assert [item for item in await h.store.list_events(h.session_id) if item.payload.get("call_id") == call_id] == events
    assert h.ordinary_jobs == []
    assert {job.id for job in await h.jobs.list_jobs(session_id=h.session_id)} == {
        h.proposals[key].job.id for key in ("A", "B")}


async def _resume_with_prior_tool(h, monkeypatch, caplog, boundary):
    if boundary == "waiting_approval":
        await _pause_with_sibling(h, monkeypatch, "denied", False, False)
    else:
        await _pause_before_model(h, "kill_before_asset" if boundary == "kill_before_asset" else False,
            False, monkeypatch, caplog)
    assert await h.redis.get(f"{h.prefix}:ordinary-repeat") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approved", "denied"])
@pytest.mark.parametrize("cold_worker,with_attachment", [
    pytest.param(False, False, id="False"), pytest.param(True, False, id="True"),
    pytest.param(False, True, id="attachment"),
    pytest.param(True, True, id="attachment-cold"),
])
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_public_pause_keeps_sibling_approval_pending_after_inflight_tool(
    prepared_approval_runtime, monkeypatch, decision, cold_worker, with_attachment,
):
    await _pause_with_sibling(prepared_approval_runtime, monkeypatch, decision, cold_worker, with_attachment)


async def _pause_with_sibling(h, monkeypatch, decision, cold_worker, with_attachment):
    h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": True})
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
    app = FastAPI()
    app.state.session_service, app.state.agent_task_dispatcher, app.state.settings = h.sessions, h.dispatcher, h.settings
    app.include_router(router)
    monitor = asyncio.create_task(asyncio.Event().wait())
    entered, release = asyncio.Event(), asyncio.Event()
    execution = None
    probe = None
    process = queue = None
    try:
        handle = h.runtime._tool_runtime_service._handlers["inspect_value"]

        async def gated_handle(arguments, context):
            assert arguments["value"] == "A"
            entered.set()
            await release.wait()
            return await _pause_tool_output(handle, arguments, context, with_attachment)

        monkeypatch.setitem(h.runtime._tool_runtime_service._handlers, "inspect_value", gated_handle)
        a = await claim_decision(h, key="A")

        async def probe():
            return await h.tasks.pause_request(a.id)

        h.runtime.register_pause_probe(h.session_id, probe)
        execution = asyncio.create_task(h.sessions.execute_claimed_approval(a, ownership_monitor=monitor))
        await asyncio.wait_for(entered.wait(), 15)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{h.session_id}/pause", json={
                "reason": "pause with sibling still awaiting review", "source": "test"})
            assert response.status_code == 200, response.text
            assert response.json()["control_state"] == "pause_requested"
            assert not execution.done() and h.effects == []
            release.set()
            paused = await execution
            assert paused.session.status.value == "paused"
            if with_attachment:
                published = _published_attachment(paused.session)
            assert [value for value, _ in h.effects] == ["A"]
            assert receipt(h, "A").applied_at is not None
            assert receipt(h, "B") is None
            sibling = await h.jobs.get_job(h.proposals["B"].job.id)
            assert sibling.status.value == "waiting_approval"
            await h.tasks.finish(a, status="paused", result_status="paused")
            h.runtime.unregister_pause_probe(h.session_id, probe)
            probe = None
            snapshot = await h.store.get_latest_snapshot(h.session_id)
            assert snapshot.graph_state["pending_turn"]["native_pause"]["schema_version"] == 2
            assert snapshot.graph_state["pending_turn"]["native_pause"]["boundary"] == "waiting_approval"
            assert snapshot.graph_state["pending_turn"]["pending_approval_ids"] == [h.proposals["B"].approval.id]
            detail = await client.get(f"/sessions/{h.session_id}")
            assert detail.status_code == 200
            paused_detail = detail.json()
            assert paused_detail["status"] == "paused" and paused_detail["is_resumable"] is True
            assert [item["id"] for item in paused_detail["pending_approvals"]] == [h.proposals["B"].approval.id]
            assert paused_detail["pending_approvals"][0]["metadata"]["framework_binding_id"] == h.binding.binding_id
            assert h.stages.get(h.initial_task_id, h.session_id).schema_version >= 42
            assert "paused_runtime_result_asset" in h.stages.get(h.initial_task_id, h.session_id).source_manifest
            from src.runtime.postgres_agent_task_store import AgentSubmissionConflict
            with pytest.raises(AgentSubmissionConflict, match="active framework Turn"):
                await claim_decision(h, key="B", decision=decision)
            if cold_worker:
                h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:sibling-pause-cold:v2"
            resumed = await client.post(f"/sessions/{h.session_id}/resume", json={"client_request_id": "sibling-pause-resume"})
            assert resumed.status_code == 202, resumed.text
            queued = resumed.json()["session"]
            assert queued["status"] == "paused" and queued["is_resumable"] is False
            assert [item["id"] for item in queued["pending_approvals"]] == [h.proposals["B"].approval.id]
            assert queued["pending_approvals"][0]["metadata"]["framework_binding_id"] == h.binding.binding_id
            if cold_worker:
                from tests.framework_worker_diagnostics import native_pause_resume_worker_process

                queue = RedisTaskQueue(h.settings.database.redis_url,
                    stream=h.settings.orchestration.agent_task_v2_stream,
                    group="cross-process-native-resume", client=h.redis)
                await queue.connect()
                assert await h.outbox.relay_once(queue) == 1
                result_key = f"{h.prefix}:sibling-pause-result"
                process = multiprocessing.get_context("spawn").Process(target=native_pause_resume_worker_process,
                    args=(h.settings, h.prefix, h.binding, result_key, None, False, None, False, None, False, h.worker_tool_key))
                process.start()
                await asyncio.to_thread(process.join, 60)
                assert not process.is_alive() and process.exitcode == 0
                assert json.loads(await h.redis.get(result_key)) == {"processed": 1, "model_calls": 0}
                successor = await h.tasks.get(resumed.json()["task"]["id"])
                assert successor.status == "completed" and successor.result_status == "waiting_approval"
                assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
            else:
                successor = await h.tasks.claim(resumed.json()["task"]["id"], worker_id="sibling-pause-reader", expected_binding=h.binding)
                await h.tasks.begin(successor, resource_id="sibling-pause-reader", fencing_token=3)

                async def forbidden_execution(*args, **kwargs):
                    raise AssertionError("Approval-checkpoint resume must not invoke or stream the graph")

                from langgraph.pregel.main import Pregel
                from dataclasses import replace
                from copy import deepcopy
                from src.application.deep_agents.result_projection import DeepAgentRuntimeError

                adapter = h.runtime._deep_agent_bound_runtime_adapter
                execute_adapter = adapter.execute

                async def reject_changed_batch(request):
                    changed = deepcopy(request.resume_approval_checkpoint)
                    changed["resume_value"]["interrupts_sha256"] = "0" * 64
                    with pytest.raises(DeepAgentRuntimeError, match="Approval checkpoint changed"):
                        await execute_adapter(replace(request, resume_approval_checkpoint=changed))
                    assert [value for value, _ in h.effects] == ["A"] and receipt(h, "B") is None
                    return await execute_adapter(request)

                with monkeypatch.context() as read_guard:
                    read_guard.setattr(Pregel, "ainvoke", forbidden_execution)
                    read_guard.setattr(Pregel, "astream", forbidden_execution)
                    read_guard.setattr(adapter, "execute", reject_changed_batch)
                    waiting = await h.sessions.execute_claimed_resume(successor, ownership_monitor=monitor)
                assert waiting.session.status.value == "waiting_approval"
                await h.tasks.finish(successor, status="completed", result_status="waiting_approval")
            detail = await client.get(f"/sessions/{h.session_id}")
            assert detail.status_code == 200
            assert detail.json()["status"] == "waiting_approval"
            assert [item["id"] for item in detail.json()["pending_approvals"]] == [h.proposals["B"].approval.id]
            after = await h.store.get_latest_snapshot(h.session_id)
            assert after.graph_state["framework_messages"] == snapshot.graph_state["framework_messages"]
            if with_attachment:
                assert _published_attachment(await h.store.get_session(h.session_id)) == published
            assert "native_pause" not in after.graph_state["model_response_summary"]
            assert [value for value, _ in h.effects] == ["A"] and receipt(h, "B") is None
            assert await h.jobs.get_job(sibling.id) == sibling
            monkeypatch.setitem(h.runtime._tool_runtime_service._handlers, "inspect_value", handle)
            b = await claim_decision(h, key="B", decision=decision)
            final = await h.sessions.execute_claimed_approval(b, ownership_monitor=monitor)
            assert final.session.status.value == "completed"
            if with_attachment:
                assert _published_attachment(final.session) == published
            await h.tasks.finish(b, status="completed", result_status="completed")
            assert [value for value, _ in h.effects] == (["A", "B"] if decision == "approved" else ["A"])
            assert receipt(h, "B").applied_at is not None
            assert h.stages.get(h.initial_task_id, h.session_id).phase == "projected"
    finally:
        release.set()
        try:
            if execution is not None:
                await asyncio.wait_for(asyncio.shield(execution), 20)
        finally:
            if process is not None:
                if process.is_alive():
                    process.terminate()
                    await asyncio.to_thread(process.join, 10)
                process.close()
            if queue is not None:
                await queue.close()
            if probe is not None:
                h.runtime.unregister_pause_probe(h.session_id, probe)
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("cold_worker,with_attachment", [
    *(pytest.param(mode, False, id=str(mode))
      for mode in (False, True, "kill", "kill_after_asset", "kill_before_asset", "repeat_pause")),
    pytest.param(False, True, id="attachment"),
    pytest.param("kill_before_asset", True, id="attachment-gap"),
    pytest.param("repeat_pause", True, id="attachment-repeat"),
])
@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
async def test_public_pause_finishes_final_approved_tool_then_resumes_same_native_graph(
    prepared_approval_runtime, cold_worker, with_attachment, monkeypatch, caplog,
):
    await _pause_before_model(prepared_approval_runtime, cold_worker, with_attachment, monkeypatch, caplog)


async def _pause_before_model(h, cold_worker, with_attachment, monkeypatch, caplog):
    caplog.set_level("INFO", logger="src.runtime.framework_message_recovery")
    h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": True})
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
    app = FastAPI()
    app.state.session_service, app.state.agent_task_dispatcher, app.state.settings = h.sessions, h.dispatcher, h.settings
    app.include_router(router)
    monitor = asyncio.create_task(asyncio.Event().wait())
    entered, release = asyncio.Event(), asyncio.Event()
    execution = None
    pause_probe = None
    process = None
    queue = None
    try:
        b = await claim_decision(h)
        await h.sessions.execute_claimed_approval(b, ownership_monitor=monitor)
        await h.tasks.finish(b, status="completed", result_status="waiting_approval")
        handle = h.runtime._tool_runtime_service._handlers["inspect_value"]

        async def gated_handle(arguments, context):
            assert arguments["value"] == "A"
            entered.set()
            await release.wait()
            return await _pause_tool_output(handle, arguments, context, with_attachment)

        monkeypatch.setitem(h.runtime._tool_runtime_service._handlers, "inspect_value", gated_handle)
        a = await claim_decision(h, key="A")

        async def pause_probe():
            return await h.tasks.pause_request(a.id)

        # The same durable probe used by Dispatcher, with no invented pause
        # result. Worker/resource lifecycle is a separate acceptance boundary.
        h.runtime.register_pause_probe(h.session_id, pause_probe)
        execution = asyncio.create_task(h.sessions.execute_claimed_approval(a, ownership_monitor=monitor))
        await asyncio.wait_for(entered.wait(), 15)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{h.session_id}/pause", json={
                "reason": "finish final approved tool before next model", "source": "test"})
            assert response.status_code == 200, response.text
            assert response.json()["control_state"] == "pause_requested"
            assert not execution.done() and [value for value, _ in h.effects] == ["B"]
            release.set()
            paused = await execution
            assert paused.session.status.value == "paused"
            if with_attachment:
                published = _published_attachment(paused.session)
            assert [value for value, _ in h.effects] == ["B", "A"]
            assert receipt(h, "A").applied_at is not None
            await h.tasks.finish(a, status="paused", result_status="paused")
            h.runtime.unregister_pause_probe(h.session_id, pause_probe)
            pause_probe = None
            snapshot = await h.store.get_latest_snapshot(h.session_id)
            assert snapshot.graph_state["pending_turn"]["native_pause"]["boundary"] == "before_model"
            stage = h.stages.get(h.initial_task_id, h.session_id)
            original = parse_graph_input_asset(stage.source_manifest["approval_graph_inputs"][a.id]["graph_input_asset"])
            assert original.runtime_preparation.identity.snapshot_id == snapshot.id
            assert stage.schema_version >= 42 and "runtime_result_asset" not in stage.source_manifest
            assert "paused_runtime_result_asset" in stage.source_manifest
            assert "application_projection_commit" in stage.source_manifest["paused_projection_parts"]
            from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

            inventory = await capture_database_backup_inventory(h.settings)
            paused_task, = [task for task in inventory.task_references if task.task_id == a.id]
            assert (paused_task.status, paused_task.result_status) == ("paused", "paused")
            assert (paused_task.session_id, paused_task.binding_id) == (h.session_id, h.binding.binding_id)
            if cold_worker:
                h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:approval-pause-cold:v2"
            resumed = await client.post(f"/sessions/{h.session_id}/resume", json={"client_request_id": "approval-pause-continue"})
            assert resumed.status_code == 202, resumed.text
            successor_id = resumed.json()["task"]["id"]
            assert successor_id, resumed.text
            successor = None
            if cold_worker == "repeat_pause":
                from tests.framework_worker_diagnostics import native_pause_resume_worker_process

                queue = RedisTaskQueue(h.settings.database.redis_url,
                    stream=h.settings.orchestration.agent_task_v2_stream,
                    group="cross-process-native-resume", client=h.redis)
                await queue.connect()
                assert await h.outbox.relay_once(queue) == 1
                jobs_before = await h.jobs.list_jobs(session_id=h.session_id)
                receipt_before = receipt(h, "A")
                result_key = f"{h.prefix}:approval-repeat-result"
                process = multiprocessing.get_context("spawn").Process(target=native_pause_resume_worker_process,
                    args=(h.settings, h.prefix, h.binding, result_key, None, False, None, False, None, True, h.worker_tool_key))
                process.start()
                reached = await wait_gate(h.redis, f"{h.prefix}:native-pause-inflight", 30, process=process)
                assert reached[1] == "model-returned"
                response = await client.post(f"/sessions/{h.session_id}/pause", json={
                    "reason": "second checkpoint after in-flight model", "source": "test"})
                assert response.status_code == 200, response.text
                assert response.json()["control_state"] == "pause_requested"
                await h.redis.rpush(f"{h.prefix}:native-pause-release", "return-model")
                await asyncio.to_thread(process.join, 60)
                assert not process.is_alive() and process.exitcode == 0
                assert json.loads(await h.redis.get(result_key)) == {"processed": 1, "model_calls": 1}
                process.close()
                process = None
                successor = await h.tasks.get(successor_id)
                assert successor.status == "paused" and successor.pause_requested
                second_snapshot = await h.store.get_latest_snapshot(h.session_id)
                second_pause = second_snapshot.graph_state["pending_turn"]["native_pause"]
                assert second_pause["boundary"] == "after_model"
                assert second_pause["checkpoint_id"] != snapshot.graph_state["pending_turn"]["native_pause"]["checkpoint_id"]
                assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
                # An admission switch cannot change this Turn's frozen right
                # to continue its already persisted second checkpoint.
                h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": False})
                second_request = {"client_request_id": "approval-pause-continue-again"}
                second_response = await client.post(f"/sessions/{h.session_id}/resume", json=second_request)
                assert second_response.status_code == 202, second_response.text
                second_id = second_response.json()["task"]["id"]
                assert second_response.json()["task"]["parent_task_id"] == successor.id
                from src.infrastructure.postgres_runtime import postgres_connect
                from src.runtime.postgres_agent_task_store import AgentSubmissionConflict
                from src.runtime.postgres_runtime_owner import lock_owner_row

                for changed_task, field in ((h.initial_task_id, "input_hash"),
                    (h.initial_task_id, "trace_id"), (a.id, "attempt_id")):
                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        try:
                            locked_session = h.tasks._lock_session(cur, h.session_id)
                            locked_owner = lock_owner_row(cur, h.settings, h.binding)
                            cur.execute(f"SELECT * FROM {h.tasks._tasks} WHERE id=%s FOR UPDATE", (second_id,))
                            queued = cur.fetchone()
                            cur.execute(f"UPDATE {h.tasks._tasks} SET {field}=%s WHERE id=%s", ("0" * 64, changed_task))
                            with pytest.raises(AgentSubmissionConflict, match="requires reconciliation"):
                                h.tasks._assert_framework_pause_resume_claim(cur, locked_session, queued, h.binding, locked_owner)
                        finally:
                            conn.rollback()
                assert (await h.tasks.get(second_id)).status == "queued"
                assert await h.outbox.relay_once(queue) == 1
                process = multiprocessing.get_context("spawn").Process(target=native_pause_resume_worker_process,
                    args=(h.settings, h.prefix, h.binding, result_key, None, False, None, False, None, False, h.worker_tool_key))
                process.start()
                await asyncio.to_thread(process.join, 60)
                assert not process.is_alive() and process.exitcode == 0
                assert json.loads(await h.redis.get(result_key)) == {"processed": 1, "model_calls": 0}
                assert (await h.tasks.get(second_id)).status == "completed"
                assert await h.redis.get(f"{h.prefix}:native-resume-child-model-calls") == "1"
                assert await h.jobs.list_jobs(session_id=h.session_id) == jobs_before
                assert receipt(h, "A") == receipt_before
                second_stage = h.stages.get(h.initial_task_id, h.session_id)
                assert second_stage.phase == "projected" and len(second_stage.pause_resumes) == 2
                assert second_stage.pause_resumes[-1].predecessor_task_id == successor.id
                assert second_stage.source_manifest["runtime_result_asset"]["task_id"] == second_id
                events_before = await h.store.list_events(h.session_id)
                second_replay = await client.post(f"/sessions/{h.session_id}/resume", json=second_request)
                assert second_replay.status_code == 202 and second_replay.json()["task"]["id"] == second_id
                assert await h.store.list_events(h.session_id) == events_before
            elif cold_worker:
                from tests.framework_worker_diagnostics import framework_worker_process

                queue = RedisTaskQueue(h.settings.database.redis_url,
                    stream=h.settings.orchestration.agent_task_v2_stream,
                    group="control-v2", client=h.redis)
                await queue.connect()
                from tests.test_framework_approval_recovery import outbox

                # The one-shot Worker must find the exact durable successor
                # delivery on its first poll, including after a cold import.
                assert outbox(h, successor_id)["stream"] == queue.stream
                assert await h.outbox.relay_once(queue) == 1
                kill_worker = cold_worker in {"kill", "kill_after_asset", "kill_before_asset"}
                pause_at = ("before_asset" if cold_worker == "kill_before_asset"
                    else "after_asset" if cold_worker == "kill_after_asset"
                    else "before_resume" if kill_worker else "none")
                process = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
                    args=(h.settings, h.prefix, h.binding, pause_at, None, h.worker_tool_key),
                    kwargs={"ordinary_before_approval": hasattr(h, "ordinary_jobs")})
                process.start()
                if kill_worker:
                    reached = await wait_gate(h.redis, f"{h.prefix}:control:entered", 30, process=process)
                    assert reached is not None and reached[1] == pause_at
                    running = await h.tasks.get(successor_id)
                    assert running.status == "running"
                    process.terminate()
                    await asyncio.to_thread(process.join, 15)
                    assert not process.is_alive() and process.exitcode != 0
                    assert await h.store.renew_turn_execution(h.session_id, running.lease_token, 0)
                    expired = await h.tasks.claim(successor_id, worker_id="approval-pause-expiry", expected_binding=h.binding)
                    assert expired.status == "recovery_required", expired.model_dump(mode="json")
                    successor = expired
                    if cold_worker in {"kill_after_asset", "kill_before_asset"}:
                        from tests.test_framework_partial_projection_recovery import reap_dead_worker_resources

                        frozen = h.stages.get(h.initial_task_id, h.session_id, include_continuations=True)
                        asset_gap = cold_worker == "kill_before_asset"
                        if asset_gap:
                            assert "runtime_result_asset" not in frozen.source_manifest
                        else:
                            original_result = frozen.source_manifest["runtime_result_asset"]
                            assert original_result["task_id"] == running.id
                        from src.runtime.framework_message_stages import (
                            FrameworkMessageStageRecoveryRequired, require_pause_resume_recovery_position,
                        )

                        record = running.model_dump(mode="json")
                        record["input_payload"] = record.pop("input")
                        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="message and pause lineage"):
                            require_pause_resume_recovery_position(frozen, record,
                                message_predecessor_id="foreign-message")
                        adapter = h.runtime._deep_agent_bound_runtime_adapter
                        if asset_gap:
                            from copy import deepcopy
                            from src.infrastructure.postgres_runtime import postgres_connect
                            from src.runtime.framework_approval_journal import (
                                FrameworkApprovalRecoveryRequired, framework_approval_tables,
                            )

                            decision = receipt(h, "A")
                            original_proof = decision.proof
                            changed_proof = deepcopy(original_proof)
                            changed_proof["application"]["tool_output_hash"] = "0" * 64
                            _, decisions = framework_approval_tables(h.settings)
                            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                                cur.execute(f"UPDATE {decisions} SET proof=%s::jsonb WHERE decision_id=%s",
                                    (json.dumps(changed_proof), decision.decision_id))
                            calls_at_gap = await h.redis.get(f"{h.prefix}:framework-adapter-calls")
                            try:
                                with pytest.raises(FrameworkApprovalRecoveryRequired, match="applied native result"):
                                    await h.tasks.ensure_framework_message_recovery(running.id,
                                        native_reader=adapter.open_native_reader)
                            finally:
                                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                                    cur.execute(f"UPDATE {decisions} SET proof=%s::jsonb WHERE decision_id=%s",
                                        (json.dumps(original_proof), decision.decision_id))
                            assert h.stages.get(h.initial_task_id, h.session_id, include_continuations=True) == frozen
                            assert await h.redis.get(f"{h.prefix}:framework-adapter-calls") == calls_at_gap
                        recovery = await h.tasks.ensure_framework_message_recovery(running.id,
                            native_reader=adapter.open_native_reader if asset_gap else None)
                        assert recovery is not None and recovery.parent_task_id == running.id, [
                            getattr(record, "reason", record.getMessage()) for record in caplog.records
                            if record.name == "src.runtime.framework_message_recovery"]
                        assert await h.tasks.ensure_framework_message_recovery(running.id) == recovery
                        if asset_gap:
                            sealed = h.stages.get(h.initial_task_id, h.session_id, include_continuations=True)
                            original_result = sealed.source_manifest["runtime_result_asset"]
                            oracle = json.loads(await h.redis.get(f"{h.prefix}:asset-gap-oracle"))
                            assert original_result["task_id"] == running.id
                            assert original_result["runtime_result"] == oracle["runtime_result"]
                            assert original_result["verification_results"] == oracle["verification_results"]
                        process.close()
                        process = None
                        await reap_dead_worker_resources(h)
                        calls_before = await h.redis.get(f"{h.prefix}:framework-adapter-calls")
                        effects_before = await h.redis.get(f"{h.prefix}:framework-effects")
                        assert await h.outbox.relay_once(queue) == 1
                        process = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
                            args=(h.settings, h.prefix, h.binding, "none", "finalize", h.worker_tool_key))
                        process.start()
                        await asyncio.to_thread(process.join, 60)
                        assert not process.is_alive() and process.exitcode == 0
                        assert (await h.tasks.get(recovery.id)).status == "completed"
                        assert (await h.tasks.get(running.id)).status == "recovery_required"
                        assert await h.redis.get(f"{h.prefix}:framework-adapter-calls") == calls_before
                        assert await h.redis.get(f"{h.prefix}:framework-effects") == effects_before
                        recovered = h.stages.get(h.initial_task_id, h.session_id, include_continuations=True)
                        assert recovered.phase == "projected"
                        assert recovered.source_manifest["runtime_result_asset"] == original_result
                        events_before = await h.store.list_events(h.session_id)
                        process.close()
                        process = None
                        # Retry both the killed original and completed finalizer
                        # through the real queue; this Worker has ACK-only rights.
                        await queue.enqueue(outbox(h, running.id)["payload"])
                        await queue.enqueue(outbox(h, recovery.id)["payload"])
                        process = multiprocessing.get_context("spawn").Process(target=framework_worker_process,
                            args=(h.settings, h.prefix, h.binding, "none", "drain", h.worker_tool_key))
                        process.start()
                        await asyncio.to_thread(process.join, 60)
                        assert not process.is_alive() and process.exitcode == 0
                        assert await h.store.list_events(h.session_id) == events_before
                        assert h.stages.get(h.initial_task_id, h.session_id, include_continuations=True) == recovered
                        assert await h.redis.get(f"{h.prefix}:framework-adapter-calls") == calls_before
                        assert await h.redis.get(f"{h.prefix}:framework-effects") == effects_before
                else:
                    await asyncio.to_thread(process.join, 60)
                    assert not process.is_alive() and process.exitcode == 0
                    successor = await h.tasks.get(successor_id)
                    assert successor.status == "completed", successor.model_dump(mode="json")
            else:
                successor = await h.tasks.claim(successor_id, worker_id="approval-pause-resume", expected_binding=h.binding)
                assert successor.status == "claimed", {"status": successor.status, "error_code": successor.error_code,
                    "result_status": successor.result_status, "reference_id": successor.reference_id,
                    "parent_task_id": successor.parent_task_id}
                await h.tasks.begin(successor, resource_id="approval-pause-test", fencing_token=5)
                from src.infrastructure.postgres_runtime import postgres_connect
                from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

                # Exercise a real changed row under the same owner transaction;
                # the approval branch must not bypass snapshot time identity.
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} "
                        "SET created_at=created_at+interval '1 second' WHERE id=%s", (snapshot.id,))
                try:
                    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="created_at"):
                        await h.stages.begin_pause_resume(successor.runtime_owner, successor.input["continuation"])
                finally:
                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} SET created_at=%s WHERE id=%s",
                            (snapshot.created_at, snapshot.id))
                assert h.stages.get(h.initial_task_id, h.session_id) == stage
                inputs = []
                run_resume = h.sessions._run_owned_resume_locked

                async def capture_input(*args, **kwargs):
                    inputs.append(kwargs["framework_graph_input"])
                    return await run_resume(*args, **kwargs)

                monkeypatch.setattr(h.sessions, "_run_owned_resume_locked", capture_input)
                final = await h.sessions.execute_claimed_resume(successor, ownership_monitor=monitor)
                assert inputs == [original]
                saved = h.stages.get(h.initial_task_id, h.session_id)
                assert saved.schema_version >= 45
                assert a.id in saved.paused_invocations
                assert saved.paused_invocations[a.id].resumed_by_task_id == successor.id
                assert "paused_runtime_result_asset" not in saved.source_manifest
                assert "paused_projection_parts" not in saved.source_manifest
                assert saved.source_manifest["pause_resume_graph_inputs"][successor.id]["invocation_source_task_id"] == a.id
                from src.runtime.task_deferred import TaskDeferred

                with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
                    FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True,
                        message_stage_max_version=44).require_message_stage_format(saved.model_dump(mode="json"))
                from copy import deepcopy
                from src.runtime.framework_message_stages import validate_message_stage
                from src.schemas.framework_approval import approval_value_hash

                for change in ("old_format", "foreign_source", "missing_source"):
                    candidate = saved.model_dump(mode="json")
                    material = candidate["source_manifest"]["pause_resume_graph_inputs"][successor.id]
                    if change == "old_format":
                        candidate["schema_version"] = 37
                    elif change == "foreign_source":
                        material["invocation_source_task_id"] = b.id
                    else:
                        material.pop("invocation_source_task_id")
                    candidate["source_sha256"] = approval_value_hash(candidate["source_manifest"])
                    with pytest.raises(FrameworkMessageStageRecoveryRequired):
                        validate_message_stage(candidate)
                # A reader-only old-writer sample keeps its original initial
                # topology. It is not new recovery authority or stored data.
                legacy = saved.model_dump(mode="json")
                legacy["schema_version"] = 37
                legacy.pop("paused_invocations", None)
                legacy.pop("approval_paused_finalizations", None)
                legacy.pop("approval_paused_settlements", None)
                # Model a genuine old writer: it never selected checkpoint
                # holds. Strip only that new marker and rehash its old inputs.
                def old_pause_writer(value):
                    if isinstance(value, dict):
                        value.pop("framework_approval_checkpoint_pause_version", None)
                        for child in value.values():
                            old_pause_writer(child)
                        if "asset_sha256" in value:
                            value["asset_sha256"] = approval_value_hash({k: v for k, v in value.items() if k != "asset_sha256"})
                    elif isinstance(value, list):
                        for child in value:
                            old_pause_writer(child)
                old_pause_writer(legacy)
                material = legacy["source_manifest"]["pause_resume_graph_inputs"][successor.id]
                material.pop("invocation_source_task_id")
                graph = material["graph_input_asset"]
                initial = legacy["source_manifest"]["graph_input_asset"]
                for key, value in initial.items():
                    if key not in {"runtime_preparation", "asset_sha256"}:
                        graph[key] = deepcopy(value)
                graph["asset_sha256"] = approval_value_hash({k: v for k, v in graph.items() if k != "asset_sha256"})
                legacy["source_sha256"] = approval_value_hash(legacy["source_manifest"])
                old = FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True, message_stage_max_version=37)
                assert old.require_message_stage_format(legacy).model_dump(mode="json") == legacy
                assert h.stages.get(h.initial_task_id, h.session_id) == saved
                await h.tasks.finish(successor, status="completed", result_status="completed")
                assert final.session.status.value == "completed"
            assert [value for value, _ in h.effects] == ["B", "A"]
            if with_attachment:
                assert _published_attachment(await h.store.get_session(h.session_id)) == published
            if cold_worker == "kill":
                assert not [item for item in await h.store.list_events(h.session_id)
                    if item.type == "turn.completed" and item.payload.get("turn_id") == h.binding.turn_id
                    and item.payload.get("session_status") == "completed"]
                return
            if not cold_worker:
                assert len(h.adapter_requests) == 3
            events = await h.store.list_events(h.session_id)
            assert len([item for item in events if item.type == "turn.completed"
                and item.payload.get("turn_id") == h.binding.turn_id
                and item.payload.get("session_status") == "completed"]) == 1
            replay = await client.post(f"/sessions/{h.session_id}/resume", json={"client_request_id": "approval-pause-continue"})
            replay_id = replay.json()["task"]["id"]
            assert replay.status_code == 202 and replay_id == successor.id
            assert await h.store.list_events(h.session_id) == events
            if not cold_worker:
                assert len(h.adapter_requests) == 3
    finally:
        release.set()
        try:
            if execution is not None:
                await asyncio.wait_for(asyncio.shield(execution), 20)
        finally:
            if process is not None and process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 10)
            if process is not None and not process.is_alive():
                process.close()
            if queue is not None:
                await queue.close()
            if pause_probe is not None:
                h.runtime.unregister_pause_probe(h.session_id, pause_probe)
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
