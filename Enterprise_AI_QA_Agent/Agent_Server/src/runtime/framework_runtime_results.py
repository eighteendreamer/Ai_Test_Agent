"""Freeze finalization input under its original execution owner, before writes.

No upstream counterpart (checked: framework message stages/application commits,
LangGraph persistence, integration plan v3 §12.1 A2-1): native graph checkpoints
do not retain our RuntimeTurnResult or Verification identities. This asset alone
does not admit a successor: message recovery must validate its lineage and all
existing parts. It never proves an application commit or permits graph replay.
"""
from __future__ import annotations

import asyncio
from datetime import datetime
import logging

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_application_projection import COMMIT_KEY, _model_hash, _tool_hash
from src.runtime.framework_message_stages import (
    FrameworkMessageStageRecoveryRequired, message_stage_table, validate_message_stage,
)
from src.runtime.postgres_runtime_owner import assert_runtime_owner, configure_runtime_owner_transaction
from src.schemas.framework_approval import approval_value_hash
from src.schemas.framework_runtime_result import FrameworkRuntimeResult, FrameworkRuntimeResultAsset
from src.schemas.session import ExecutionEvent


logger = logging.getLogger(__name__)
RESULT_KEY = "runtime_result_asset"
PAUSED_RESULT_KEY = "paused_runtime_result_asset"
APPROVAL_TASK_OPERATIONS = frozenset({"approval_resume", "approval_recover"})


def _require(condition, message):
    if not condition:
        raise FrameworkMessageStageRecoveryRequired(message)


def _approval_preparation(stage, task):
    from src.schemas.framework_graph_input import FrameworkApprovalGraphInput

    inputs = (stage.source_manifest or {}).get("approval_graph_inputs") or {}
    raw = inputs.get(task["id"])
    if raw is None:
        return None
    preparation = FrameworkApprovalGraphInput.model_validate(raw)
    _require(preparation.task_id == task["id"] and preparation.attempt_id == task["attempt_id"]
        and preparation.approval_id == task["reference_id"]
        and preparation.decision_id == (task["input_payload"] or {}).get("decision_id")
        and preparation.graph_input_asset.runtime_preparation.identity.binding.model_dump(mode="json") == task["runtime_binding"],
        "Runtime result preparation differs from its original approval task")
    return preparation


def _pause_resume_link(stage, task):
    from src.runtime.framework_message_stages import require_pause_resume_link

    return require_pause_resume_link(stage, task)


def runtime_result_lineage(stage, task):
    """A continuation may project only under its exact claimed owner link."""
    if task["operation"] == "manual_resume":
        link = _pause_resume_link(stage, task)
        return {(link.task_id, link.owner_attempt_id, link.owner_epoch)}
    if task["operation"] in APPROVAL_TASK_OPERATIONS:
        preparation = _approval_preparation(stage, task)
        _require(preparation is not None, "Runtime result has no original approval preparation")
        return {(preparation.task_id, preparation.attempt_id, preparation.owner_epoch)}
    return {(stage.current_task_id, stage.owner_attempt_id, stage.owner_epoch),
        *((link.predecessor_task_id, link.predecessor_attempt_id, link.predecessor_owner_epoch)
            for link in stage.recoveries)}


def _task_user_message(stage, task):
    if task["operation"] == "manual_resume":
        from src.schemas.framework_graph_input import FrameworkPreparedGraphInputAsset

        _pause_resume_link(stage, task)
        prepared = _prepared_graph_input(stage, task)
        _require(isinstance(prepared, FrameworkPreparedGraphInputAsset),
            "Runtime result has no original prepared pause-resume GraphInput")
        return str((prepared.runtime_preparation.initial_state or {}).get("user_message") or "")
    if task["operation"] in APPROVAL_TASK_OPERATIONS:
        preparation = _approval_preparation(stage, task)
        _require(preparation is not None, "Runtime result has no original approval preparation")
        return str((preparation.graph_input_asset.runtime_preparation.initial_state or {}).get("user_message") or "")
    return task["input_payload"].get("content", "")


def lock_runtime_result_stage(cur, settings, owner, *, allow_projected=False):
    """Share the same owner/stage admission with transactional part writers."""
    configure_runtime_owner_transaction(cur, settings)
    assert_runtime_owner(cur, settings, owner)
    cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s FOR UPDATE", (owner.task_id,))
    task = cur.fetchone()
    cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE binding_id=%s FOR UPDATE",
        (owner.binding.binding_id,))
    row = cur.fetchone()
    _require(row is not None, "Runtime result has no message stage")
    stage = validate_message_stage(row["record"])
    phase_is_writable = stage.phase == "runtime_submitted"
    phase_is_projected_retry = (allow_projected and task is not None
        and task["operation"] == "manual_resume" and stage.phase == "projected"
        and COMMIT_KEY in (stage.source_manifest or {}))
    _require(task is not None and task["status"] == "running"
        and task["attempt_id"] == owner.attempt_id
        and task["runtime_binding"] == owner.binding.model_dump(mode="json")
        and task["session_id"] == owner.binding.session_id and task["turn_id"] == owner.binding.turn_id
        and (phase_is_writable or phase_is_projected_retry),
        "Runtime result has no matching active execution owner")
    message_owner = (task["operation"] in {"message", "message_recover"}
        and stage.current_task_id == owner.task_id
        and stage.owner_attempt_id == owner.attempt_id and stage.owner_epoch == owner.owner_epoch)
    preparation = _approval_preparation(stage, task) if task["operation"] in APPROVAL_TASK_OPERATIONS else None
    approval_owner = (preparation is not None and preparation.owner_epoch == owner.owner_epoch)
    pause_link = _pause_resume_link(stage, task) if task["operation"] == "manual_resume" else None
    pause_resume_owner = (pause_link is not None
        and (pause_link.task_id, pause_link.owner_attempt_id, pause_link.owner_epoch)
            == (owner.task_id, owner.attempt_id, owner.owner_epoch)
        and stage.owner_attempt_id == owner.attempt_id and stage.owner_epoch == owner.owner_epoch)
    if task["operation"] == "approval_recover" and (stage.approval_finalizations or stage.approval_paused_finalizations):
        from src.runtime.framework_approval_finalization import is_finalization_task, validate_finalization_link, finalization_links_field
        from src.runtime.framework_approval_recovery import require_successor_proof

        if is_finalization_task(task):
            require_successor_proof(cur, settings, task)
            validate_finalization_link(cur, settings, task, current=True)
            link = getattr(stage, finalization_links_field(stage))[-1]
            approval_owner = ((link.task_id, link.owner_attempt_id, link.owner_epoch)
                == (owner.task_id, owner.attempt_id, owner.owner_epoch))
    _require(message_owner or approval_owner or pause_resume_owner,
        "Runtime result has no matching active message, approval or pause-resume owner")
    return stage, task


def runtime_result_source(stage):
    source = dict(stage.source_manifest or {})
    source.pop(RESULT_KEY, None)
    source.pop(PAUSED_RESULT_KEY, None)
    source.pop("paused_projection_parts", None)
    source.pop(COMMIT_KEY, None)
    source.pop("snapshot_projection_commit", None)
    source.pop("event_projection_commits", None)
    source.pop("observation_projection_asset", None)
    source.pop("observation_projection_commits", None)
    source.pop("post_commit_memory_intent", None)
    source.pop("post_commit_memory_plan", None)
    source.pop("post_commit_memory_execution", None)
    return source


def validate_runtime_result(cur, settings, owner, stage, task, raw):
    return validate_runtime_result_binding(cur, settings, owner.binding, stage, task, raw)


def _prepared_graph_input(stage, task):
    from src.schemas.framework_graph_input import parse_graph_input_asset

    raw = (stage.source_manifest or {}).get("graph_input_asset")
    if task["operation"] == "manual_resume":
        from src.schemas.framework_graph_input import FrameworkPauseResumeGraphInput

        value = ((stage.source_manifest or {}).get("pause_resume_graph_inputs") or {}).get(task["id"])
        _require(value is not None, "Runtime result has no pause invocation preparation")
        preparation = FrameworkPauseResumeGraphInput.model_validate(value)
        link = _pause_resume_link(stage, task)
        _require((preparation.task_id, preparation.attempt_id, preparation.owner_epoch)
            == (link.task_id, link.owner_attempt_id, link.owner_epoch),
            "Runtime result preparation differs from its original pause owner")
        raw = preparation.graph_input_asset.model_dump(mode="json")
    elif task["operation"] in APPROVAL_TASK_OPERATIONS:
        preparation = _approval_preparation(stage, task)
        raw = preparation.graph_input_asset.model_dump(mode="json") if preparation is not None else None
    return parse_graph_input_asset(raw) if raw is not None else None


def _require_prepared_identity(stage, task, asset):
    """Compare original application intent, not database-assigned row headers."""
    prepared = _prepared_graph_input(stage, task)
    if prepared is None or prepared.schema_version == 1:
        return
    identity = (_pause_resume_link(stage, task).intent.projection_identity
        if task["operation"] == "manual_resume" else prepared.runtime_preparation.identity)
    snapshot = asset.runtime_result.snapshot
    _require(identity.binding == asset.binding and identity.assistant_message_id == asset.assistant_message_id
        and identity.snapshot_id == snapshot.id and identity.snapshot_version == snapshot.version
        and identity.snapshot_created_at == snapshot.created_at,
        "Runtime result differs from its original preparation identity")
    from src.schemas.framework_cognitive_result import STRUCTURED_OUTPUT_VERSION_KEY

    expected = prepared.feature_flags.get("structured_output_version")
    _require(all((state.get("context_bundle") or {}).get(STRUCTURED_OUTPUT_VERSION_KEY) == expected
        for state in (asset.runtime_result.state, snapshot.graph_state)),
        "Runtime result changed its original structured output contract")
    from src.schemas.framework_summary import SUMMARY_COVERAGE_VERSION_KEY

    expected_summary = prepared.feature_flags.get("summary_coverage_version")
    _require(all((state.get("context_bundle") or {}).get(SUMMARY_COVERAGE_VERSION_KEY) == expected_summary
        for state in (asset.runtime_result.state, snapshot.graph_state)),
        "Runtime result changed its original native summary coverage contract")


def validate_runtime_result_binding(cur, settings, binding, stage, task, raw, *, committed=False):
    """Read original facts before claim too; this grants no execution ownership."""
    from src.runtime.framework_approval_finalization import is_finalization_task, validate_finalization_link

    if task["operation"] == "approval_recover" and is_finalization_task(task):
        from src.runtime.framework_approval_recovery import require_successor_proof

        require_successor_proof(cur, settings, task)
        admitted, asset, producer, link, session = validate_finalization_link(cur, settings, task)
        _require(raw == (admitted.source_manifest or {}).get(RESULT_KEY), "Approval finalization original asset changed")
        return asset
    asset = FrameworkRuntimeResultAsset.model_validate(raw)
    if (stage.schema_version >= 35 and task["operation"] in {"message", "message_recover"}
        and asset.task_id != task["id"] and any(link.task_id == asset.task_id for link in stage.pause_resumes)):
        # Read the retained producer's identity, not the successor's snapshot
        # allocation. Live write authority is checked by lock_runtime_result_stage.
        _require(task["id"] in {stage.task_id, stage.current_task_id}
            and (task["operation"] == "message" or any(
                link.resume_phase == "pause_finalizing" for link in stage.recoveries)),
            "Pause finalization result has no admitted reader lineage")
        cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (asset.task_id,))
        producer = cur.fetchone()
        _require(producer is not None and producer["operation"] == "manual_resume"
            and producer["runtime_binding"] == binding.model_dump(mode="json"),
            "Pause finalization result has no original producer")
        task = producer
    lineage = runtime_result_lineage(stage, task)
    _require(asset.binding == binding and asset.input_sha256 == stage.input_sha256
        and asset.execution_sha256 == stage.execution_sha256
        and asset.source_sha256 == approval_value_hash(runtime_result_source(stage))
        and asset.user_message == _task_user_message(stage, task)
        and asset.assistant_message_id != stage.user_message_id
        and (asset.task_id, asset.attempt_id, asset.owner_epoch) in lineage,
        "Runtime result identity or frozen input changed")
    _require(asset.model_calls_sha256 == _model_hash(cur, settings, binding)
        and asset.tool_jobs_sha256 == _tool_hash(cur, settings, binding),
        "Runtime result execution facts changed")
    _require_prepared_identity(stage, task, asset)
    prepared = _prepared_graph_input(stage, task)
    # A1 / settlement rechecks the atomic commit and its original rows, not
    # A2's independently retained native completion material. The commit hashes
    # the entire original asset (including projection time); writes and result
    # reconstruction retain the stronger completion-original comparison.
    if not committed and prepared is not None and "result_projection_version" in prepared.feature_flags:
        expected_time = _result_projection_at(cur, settings, binding, stage, task,
            (asset.task_id, asset.attempt_id, asset.owner_epoch), asset.runtime_result.model_dump(mode="json"))
        _require(asset.model_dump(mode="json")["projection_at"] == expected_time,
            "Runtime result original projection time changed")
    return asset


def _result_projection_at(cur, settings, binding, stage, task, producer, result):
    prepared = _prepared_graph_input(stage, task)
    if prepared is None or "result_projection_version" not in prepared.feature_flags:
        # Historical assets keep their original normal-execution allocation;
        # this absence never grants asset-gap sealing permission.
        return datetime.utcnow().isoformat()
    from src.runtime.framework_event_completion import read_completion

    terminal = (result["state"].get("model_response_summary") or {}).get("native_terminal")
    read = read_completion(cur, settings, binding, terminal)
    _require((read.completion.task_id, read.completion.attempt_id, read.completion.owner_epoch)
        == producer
        and read.event_log == result["state"].get("event_log"),
        "Runtime result differs from its original durable completion boundary")
    # Keep the original terminal event's declared time and JSON representation:
    # legacy graph-log boundary, or versioned native checkpoint creation time.
    # Neither is an asset/application commit timestamp.
    return ExecutionEvent(session_id=binding.session_id, **read.event_log[-1]).model_dump(mode="json")["timestamp"]


def _freeze_runtime_result(cur, settings, binding, stage, task, *, owner_epoch, result,
    assistant_message_id, user_message, verifications):
    """One asset builder for normal execution and separately authorized sealing.

    Callers must hold their own live-owner/admission locks. This helper neither
    authorizes a producer nor changes the result's original producer identity.
    """
    manifest = dict(stage.source_manifest or {})
    _require(COMMIT_KEY not in manifest, "Runtime result cannot be replaced after application commit")
    _require(user_message == _task_user_message(stage, task) and assistant_message_id != stage.user_message_id,
        "Runtime result differs from its admitted user input")
    if RESULT_KEY in manifest:
        asset = validate_runtime_result_binding(cur, settings, binding, stage, task, manifest[RESULT_KEY])
        _require(asset.runtime_result.model_dump(mode="json") == result
            and asset.assistant_message_id == assistant_message_id and asset.user_message == user_message,
            "Runtime result asset is immutable")
        return asset
    values = dict(binding=binding.model_dump(mode="json"), task_id=task["id"],
        attempt_id=task["attempt_id"], owner_epoch=owner_epoch, input_sha256=stage.input_sha256,
        source_sha256=approval_value_hash(runtime_result_source(stage)), execution_sha256=stage.execution_sha256,
        model_calls_sha256=_model_hash(cur, settings, binding), tool_jobs_sha256=_tool_hash(cur, settings, binding),
        runtime_result=result, assistant_message_id=assistant_message_id, user_message=user_message,
        verification_results=verifications,
        projection_at=_result_projection_at(cur, settings, binding, stage, task,
            (task["id"], task["attempt_id"], owner_epoch), result),
        schema_version=1, scope="completed_message_finalization_input")
    asset = FrameworkRuntimeResultAsset(**values, asset_sha256=approval_value_hash(values))
    _require_prepared_identity(stage, task, asset)
    manifest[RESULT_KEY] = asset.model_dump(mode="json")
    result_version = 17 if task["operation"] in APPROVAL_TASK_OPERATIONS else 7
    updated = validate_message_stage(stage.model_copy(update={"schema_version": max(result_version, stage.schema_version),
        "source_manifest": manifest, "source_sha256": approval_value_hash(manifest)}).model_dump())
    cur.execute(f"UPDATE {message_stage_table(settings)} SET record=%s::jsonb WHERE task_id=%s",
        (updated.model_dump_json(), stage.task_id))
    return asset


def require_paused_original_in_transaction(cur, tasks, binding, task_id, raw, *, continuation, verified_tools=None):
    """Authenticate original approval-pause material on the caller's cursor.

    No upstream counterpart (checked: completed original reader, applied tool
    reader, native pause identity kernel and v4 §11): pause keeps undecided
    work and cannot use completion-only evidence. This grants no writes or
    recovery admission, even when the producer is still a live owner.
    """
    from src.application.deep_agents.native_pause import require_native_pause_original
    from src.application.deep_agents.framework_transcript import deserialize_messages
    from src.runtime.framework_tool_materials import (
        read_original_tool_inputs, read_unapproved_tool_materials, read_prepared_approval_materials,
    )
    from src.application.runtime.tool_messages import waiting_tool_record
    from src.application.runtime.turn_projection import project_runtime_snapshot
    from src.application.testing.verification_service import VerificationService
    from src.runtime.framework_application_projection import _require_event_intent
    from src.runtime.framework_approval_journal import FrameworkApprovalJournal
    from src.runtime.framework_event_completion import original_checkpoint_source
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
    from src.runtime.postgres_tool_job_store import _job_from_row
    from src.schemas.framework_graph_input import FrameworkNativePause
    from src.schemas.framework_runtime_result import FrameworkPausedRuntimeResultAsset
    from src.schemas.session import ToolApprovalRequest
    from src.schemas.tool_runtime import ToolExecutionRecord

    settings = tasks._settings
    _require(continuation._settings == settings, "Paused result requires its shared original material store")
    asset = FrameworkPausedRuntimeResultAsset.model_validate(raw)
    cur.execute(f"SELECT id,project_id::text AS project_id FROM {settings.database.postgres_session_table} "
        "WHERE id=%s FOR SHARE", (binding.session_id,))
    session = cur.fetchone()
    cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (task_id,))
    task = cur.fetchone()
    _require(session is not None and task is not None and task["operation"] in APPROVAL_TASK_OPERATIONS
        and session["project_id"] == task["project_id"]
        and task["runtime_binding"] == binding.model_dump(mode="json")
        and task["session_id"] == binding.session_id and task["turn_id"] == binding.turn_id
        and asset.binding == binding and asset.task_id == task_id and asset.attempt_id == task["attempt_id"]
        and task["pause_requested"] and not task["interrupt_requested"],
        "Paused result has no matching original requested approval task")
    cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE binding_id=%s FOR UPDATE", (binding.binding_id,))
    row = cur.fetchone()
    _require(row is not None, "Paused result original stage is missing")
    stage = validate_message_stage(row["record"])
    preparation = _approval_preparation(stage, task)
    _require(stage.phase == "runtime_submitted" and preparation is not None
        and preparation.owner_epoch == asset.owner_epoch
        and asset.input_sha256 == stage.input_sha256 and asset.execution_sha256 == stage.execution_sha256
        and asset.source_sha256 == approval_value_hash(runtime_result_source(stage)),
        "Paused result original preparation or source changed")
    initial = preparation.graph_input_asset.runtime_preparation
    identity = initial.identity
    _require(identity.binding == binding and asset.assistant_message_id == identity.assistant_message_id
        and asset.runtime_result.snapshot.id == identity.snapshot_id
        and asset.runtime_result.snapshot.version == identity.snapshot_version
        and asset.runtime_result.snapshot.created_at == identity.snapshot_created_at
        and asset.user_message == initial.initial_state["user_message"],
        "Paused result differs from its original projection identity")
    if task["operation"] == "approval_recover":
        from src.runtime.framework_approval_recovery import require_successor_lineage

        require_successor_lineage(cur, settings, task)
    source = original_checkpoint_source(cur, settings, binding, task, preparation.owner_epoch)
    _require(source.worker_id == task["worker_id"], "Paused result original producer attempt changed")
    ledger = PostgresFrameworkModelCalls(settings)
    budget = ledger._snapshot(cur, binding)
    _require(all(call.phase == "completed" for call in budget.calls)
        and asset.model_calls_sha256 == approval_value_hash(budget.model_dump(mode="json")),
        "Paused result original model facts changed")
    cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s", (stage.task_id,))
    root = cur.fetchone()
    _require(root is not None and root["operation"] == "message" and root["runtime_binding"] == task["runtime_binding"]
        and root["project_id"] == task["project_id"] and root["input_hash"] == stage.input_sha256
        and tasks._v2_input_hash(root["input_payload"], binding, budget.policy) == stage.input_sha256,
        "Paused result original admitted root input changed")
    cur.execute(f"SELECT role,content,metadata,session_id FROM {settings.database.postgres_message_table} WHERE id=%s",
        (root["user_message_id"],))
    user = cur.fetchone()
    _require(user is not None and root["user_message_id"] == stage.user_message_id
        and user["session_id"] == binding.session_id and user["role"] == "user"
        and user["content"] == root["input_payload"].get("content", "").strip()
        and user["metadata"].get("turn_id") == binding.turn_id, "Paused result original user message changed")
    cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} WHERE session_id=%s AND turn_id=%s ORDER BY id FOR SHARE",
        (binding.session_id, binding.turn_id))
    jobs = [_job_from_row(item) for item in cur.fetchall()]
    _require(asset.tool_jobs_sha256 == approval_value_hash([job.model_dump(mode="json") for job in jobs]),
        "Paused result original ToolJobs changed")
    tools = read_original_tool_inputs(cur, settings, jobs)
    _require(verified_tools is None or verified_tools == tools,
        "Paused original tool materials changed during object verification")
    result = asset.runtime_result
    from src.schemas.framework_verification_projection import VERIFICATION_PREPARATION_KEY
    from src.application.models.framework_model_budget_projection import read_model_budget_material

    original_state = initial.initial_state
    _require(all(result.state.get(name) == original_state.get(name)
        for name in ("user_message", "normalized_input", "trace_id", "selected_model_key"))
        and result.state["context_bundle"].get(VERIFICATION_PREPARATION_KEY)
            == original_state["context_bundle"].get(VERIFICATION_PREPARATION_KEY),
        "Paused result changed its original request or Verification rules")
    captured_budget = result.state["model_response_summary"].get("root_model_budget")
    _require((read_model_budget_material(binding, captured_budget) == budget) if captured_budget is not None
        else not budget.calls, "Paused result original root model budget changed")
    projected_snapshot = project_runtime_snapshot(session_id=binding.session_id, state=result.state,
        snapshot_id=identity.snapshot_id, version=identity.snapshot_version, created_at=identity.snapshot_created_at)
    _require(projected_snapshot.model_dump(mode="json") == result.snapshot.model_dump(mode="json"),
        "Paused result snapshot differs from the original state projection")
    pause = FrameworkNativePause.model_validate(result.pending_turn["native_pause"])
    _require(pause.reason == task["pause_reason"], "Paused result differs from its durable pause request")
    from src.application.runtime.state_persistence import build_pending_turn

    expected_pending = build_pending_turn(result.state, "paused")
    expected_pending.update(native_pause=pause.model_dump(mode="json"), pause_reason=pause.reason,
        resume_at="native_checkpoint")
    _require(approval_value_hash(expected_pending) == approval_value_hash(result.pending_turn),
        "Paused result nested continuation differs from its original state projection")
    pending_native = require_native_pause_original(cur, settings, source, preparation.graph_input_asset,
        pause, result.state["framework_messages"])
    native_by_id = {item.interrupt_id: item for item in pending_native}
    journal = FrameworkApprovalJournal(settings)
    rows = result.state.get("tool_results", [])
    # A governance refusal has an application ordinal and ACKs but no Job.
    # Every approval, including an undecided one, still needs its own Job.
    records = {row["job_id"]: row for row in rows if row.get("job_id") is not None}
    slots = {index: ToolExecutionRecord.model_validate(row) for index, row in enumerate(rows, start=1)
        if row.get("approval_id") is None}
    jobless = sum(record.job_id is None for record in slots.values())
    _require(len(rows) == len(records) + jobless and set(records) == {job.id for job in jobs},
        "Paused result has missing or foreign original tool records")
    approvals = {item["id"]: item for item in result.approvals}
    matched_pending, settled_approvals, ordinary_jobs = set(), [], []
    for job in jobs:
        record = ToolExecutionRecord.model_validate(records[job.id])
        if job.status.value == "waiting_approval":
            cur.execute(f"SELECT * FROM {settings.database.postgres_approval_table} WHERE id=%s FOR SHARE", (record.approval_id,))
            approved_row = cur.fetchone()
            _require(approved_row is not None and approved_row["status"] == "pending"
                and job.started_at is None and job.completed_at is None,
                "Paused original pending approval was decided or executed")
            approval = ToolApprovalRequest.model_validate(approved_row)
            link = journal.require_link_in_transaction(cur, binding, approval.id, approved_row)
            native = native_by_id.get(link.interrupt_id)
            _require(native is not None and all(getattr(link, name) == getattr(native, name)
                for name in type(native).model_fields)
                and journal.get_receipt_in_transaction(cur, approval.id) is None
                and approval_value_hash(approval.model_dump(mode="json")) == approval_value_hash(approvals.get(approval.id))
                and waiting_tool_record(approval, job).model_dump(mode="json") == record.model_dump(mode="json"),
                "Paused original pending approval identity or waiting projection changed")
            matched_pending.add(link.interrupt_id)
        elif record.approval_id is not None:
            settled_approvals.append(records[job.id])
        else:
            ordinary_jobs.append(job)
    _require(matched_pending == set(native_by_id), "Paused native approval batch differs from original business waiting state")
    materials = list(read_prepared_approval_materials(cur, binding,
        stage.source_manifest.get("approval_graph_inputs", {}), settled_approvals, continuation=continuation).values())
    materials.extend(read_unapproved_tool_materials(preparation.graph_input_asset, binding,
        deserialize_messages(result.state["framework_messages"]), ordinary_jobs, ordinary_slots=slots,
        event_log=result.state["event_log"], projected_outputs=tools.outputs))
    original_messages = {item.message.id: item.message.model_dump(mode="json") for item in materials}
    _require(len(result.tool_messages) == len(original_messages) == len(materials)
        and {item.id: item.model_dump(mode="json") for item in result.tool_messages} == original_messages,
        "Paused result tool messages differ from their original materials")
    for item in result.state["event_log"]:
        event = ExecutionEvent(session_id=binding.session_id, **item)
        cur.execute(f"SELECT * FROM {settings.database.postgres_event_table} WHERE id=%s", (event.id,))
        _require_event_intent(cur.fetchone(), event)
    expected = VerificationService().build_results(session_id=binding.session_id, turn_id=binding.turn_id,
        trace_id=result.state["trace_id"], tool_results=result.state["tool_results"], context_bundle=result.state["context_bundle"])
    _require([item.model_dump(mode="json") for item in asset.verification_results]
        == [item.model_dump(mode="json") for item in expected], "Paused result original Verification changed")
    return asset


class FrameworkRuntimeResults:
    def __init__(self, tasks):
        self._tasks, self._settings = tasks, tasks._settings

    async def load_paused(self, owner, *, continuation):
        """Original paused material and already-written parts, never a completion read."""
        def read():
            from src.runtime.framework_finalization_projection import require_partial_finalization
            from src.runtime.framework_projection_source import PausedProjectionSource
            from src.runtime.framework_tool_materials import verify_turn_tool_objects

            verified = verify_turn_tool_objects(self._settings, owner.binding)
            with postgres_connect(self._settings) as connection, connection.cursor() as cur:
                session = self._tasks._lock_session(cur, owner.binding.session_id)
                stage, task = lock_runtime_result_stage(cur, self._settings, owner)
                raw = (stage.source_manifest or {}).get(PAUSED_RESULT_KEY)
                _require(raw is not None, "Original paused material is missing")
                asset = require_paused_original_in_transaction(cur, self._tasks, owner.binding, raw.get("task_id"), raw,
                    continuation=continuation, verified_tools=verified)
                require_partial_finalization(cur, self._settings, session["metadata"] or {},
                    PausedProjectionSource(stage, owner, asset), asset)
                return asset
        return await asyncio.to_thread(read)

    async def freeze_paused(self, owner, *, runtime_result, assistant_message_id, user_message,
                            verification_results, continuation):
        """Freeze the original approval pause after verifying the retained tool objects."""
        result = FrameworkRuntimeResult.from_result(runtime_result).model_dump(mode="json")
        verifications = [item.model_dump(mode="json") for item in verification_results]

        def write():
            from src.runtime.framework_approval_continuation import FrameworkApprovalContinuation
            from src.runtime.framework_tool_materials import verify_turn_tool_objects
            from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
            from src.schemas.framework_runtime_result import FrameworkPausedRuntimeResultAsset

            _require(isinstance(continuation, FrameworkApprovalContinuation)
                and continuation._settings == self._settings, "Pause freeze requires its original approval material reader")
            verified = verify_turn_tool_objects(self._settings, owner.binding)
            with postgres_connect(self._settings) as connection, connection.cursor() as cur:
                self._tasks._lock_session(cur, owner.binding.session_id)
                stage, task = lock_runtime_result_stage(cur, self._settings, owner)
                _require(task["operation"] in APPROVAL_TASK_OPERATIONS
                    and RESULT_KEY not in stage.source_manifest and COMMIT_KEY not in stage.source_manifest,
                    "Pause freeze requires an uncompleted original approval invocation")
                jobs = [job.model_dump(mode="json") for job in verified.jobs]
                budget = PostgresFrameworkModelCalls(self._settings)._snapshot(cur, owner.binding)
                values = dict(schema_version=3, scope="paused_turn_finalization_input",
                    binding=owner.binding.model_dump(mode="json"), task_id=owner.task_id, attempt_id=owner.attempt_id,
                    owner_epoch=owner.owner_epoch, input_sha256=stage.input_sha256, execution_sha256=stage.execution_sha256,
                    source_sha256=approval_value_hash(runtime_result_source(stage)),
                    model_calls_sha256=approval_value_hash(budget.model_dump(mode="json")), tool_jobs_sha256=approval_value_hash(jobs),
                    runtime_result=result, assistant_message_id=assistant_message_id, user_message=user_message,
                    verification_results=verifications, projection_at=result["events"][-1]["timestamp"])
                raw = {**values, "asset_sha256": approval_value_hash(values)}
                asset = require_paused_original_in_transaction(cur, self._tasks, owner.binding, owner.task_id, raw,
                    continuation=continuation, verified_tools=verified)
                manifest = dict(stage.source_manifest)
                if PAUSED_RESULT_KEY in manifest:
                    existing = FrameworkPausedRuntimeResultAsset.model_validate(manifest[PAUSED_RESULT_KEY])
                    _require(existing == asset, "Original paused result material is immutable")
                    return existing
                manifest[PAUSED_RESULT_KEY] = asset.model_dump(mode="json")
                updated = validate_message_stage(stage.model_copy(update={"schema_version": max(40, stage.schema_version),
                    "source_manifest": manifest, "source_sha256": approval_value_hash(manifest)}).model_dump(mode="json"))
                assert_runtime_owner(cur, self._settings, owner)
                cur.execute(f"UPDATE {message_stage_table(self._settings)} SET record=%s::jsonb WHERE task_id=%s",
                    (updated.model_dump_json(), stage.task_id))
                return asset
        try:
            asset = await asyncio.to_thread(write)
        except Exception as exc:
            logger.warning("framework_paused_result_freeze_rejected", extra={"task_id": owner.task_id,
                "binding_id": owner.binding.binding_id, "error_type": type(exc).__name__})
            raise
        logger.info("framework_paused_result_frozen", extra={"task_id": owner.task_id,
            "binding_id": owner.binding.binding_id, "asset_sha256": asset.asset_sha256})
        return asset

    async def read_paused_original(self, binding, task_id, raw, *, continuation):
        """Read and authenticate original pause material; never seal or dispatch."""
        def read():
            from src.runtime.framework_tool_materials import verify_turn_tool_objects

            verified = verify_turn_tool_objects(self._settings, binding)
            with postgres_connect(self._settings) as connection, connection.cursor() as cur:
                configure_runtime_owner_transaction(cur, self._settings)
                return require_paused_original_in_transaction(cur, self._tasks, binding, task_id, raw,
                    continuation=continuation, verified_tools=verified)
        try:
            result = await asyncio.to_thread(read)
        except Exception as exc:
            logger.warning("framework_pause_original_read_rejected", extra={"task_id": task_id,
                "binding_id": binding.binding_id, "error_type": type(exc).__name__})
            raise
        logger.info("framework_pause_original_read", extra={"task_id": task_id,
            "binding_id": binding.binding_id, "asset_sha256": result.asset_sha256})
        return result

    async def freeze_controlled_case(self, owner, *, runtime_result, native, approval_continuations=None, capabilities=None):
        """Shared asset family, original formal attempt; not a message-stage."""
        from src.runtime.controlled_case_results import ControlledCaseResults

        return await ControlledCaseResults(self._tasks, approval_continuations=approval_continuations,
            capabilities=capabilities).freeze(owner, runtime_result=runtime_result, native=native)

    async def load_controlled_case(self, owner, *, native, approval_continuations=None, capabilities=None, reader=None):
        from src.runtime.controlled_case_results import ControlledCaseResults

        return await ControlledCaseResults(self._tasks, approval_continuations=approval_continuations,
            capabilities=capabilities, reader=reader).load(owner, native=native)

    async def read_completed_message(self, binding, task_id, *, native_reader):
        """Read the original ordinary message; no asset or successor is saved."""
        from src.runtime.framework_message_result_reader import read_completed_message

        return await read_completed_message(self._tasks, binding, task_id, native_reader=native_reader)

    async def read_completed_approval(self, binding, task_id, *, continuation, agent=None, saver=None, native_reader=None):
        """Assemble original output only; never freeze, admit or finalize it.

        The caller supplies a schema reader factory, or the existing official
        graph and bound saver; never a native proof or replacement originals.
        This historical read does not authorize execution or asset persistence.
        """
        from src.runtime.framework_approval_result_reader import read_completed_approval

        return await read_completed_approval(self._tasks, binding, task_id,
            agent=agent, saver=saver, continuation=continuation, native_reader=native_reader)

    def _locked_stage(self, cur, owner):
        return lock_runtime_result_stage(cur, self._settings, owner)

    def _validate(self, cur, owner, stage, task, raw):
        return validate_runtime_result(cur, self._settings, owner, stage, task, raw)

    async def freeze(self, owner, *, runtime_result, assistant_message_id, user_message, verification_results):
        # Snapshot all mutable caller values before entering the synchronous DB
        # transaction. Pydantic rejects arbitrary process objects; the digest
        # also rejects non-finite JSON numbers rather than stringifying them.
        result = FrameworkRuntimeResult.from_result(runtime_result).model_dump(mode="json")
        verifications = [item.model_dump(mode="json") for item in verification_results]

        def write():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                stage, task = self._locked_stage(cur, owner)
                return _freeze_runtime_result(cur, self._settings, owner.binding, stage, task,
                    owner_epoch=owner.owner_epoch, result=result, assistant_message_id=assistant_message_id,
                    user_message=user_message, verifications=verifications)

        try:
            asset = await asyncio.to_thread(write)
        except Exception as exc:
            logger.warning("framework_runtime_result_freeze_rejected", extra={"task_id": owner.task_id,
                "binding_id": owner.binding.binding_id, "owner_epoch": owner.owner_epoch,
                "error_type": type(exc).__name__})
            raise
        logger.info("framework_runtime_result_frozen", extra={"task_id": owner.task_id,
            "binding_id": owner.binding.binding_id, "asset_sha256": asset.asset_sha256})
        return asset

    async def load(self, owner):
        """Read only: no successor admission, projection, model or tool call."""
        def read():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                stage, task = self._locked_stage(cur, owner)
                raw = (stage.source_manifest or {}).get(RESULT_KEY)
                _require(raw is not None, "Original runtime result asset is missing")
                asset = self._validate(cur, owner, stage, task, raw)
                if ((stage.recoveries and stage.recoveries[-1].resume_phase == "finalizing")
                    or (stage.approval_finalizations and stage.approval_finalizations[-1].task_id == owner.task_id)):
                    from src.runtime.framework_finalization_projection import require_partial_finalization

                    cur.execute(f"SELECT metadata FROM {self._settings.database.postgres_session_table} WHERE id=%s",
                        (owner.binding.session_id,))
                    require_partial_finalization(cur, self._settings, cur.fetchone()["metadata"] or {}, stage, asset)
                return asset

        try:
            return await asyncio.to_thread(read)
        except Exception as exc:
            logger.warning("framework_runtime_result_read_rejected", extra={"task_id": owner.task_id,
                "binding_id": owner.binding.binding_id, "error_type": type(exc).__name__})
            raise
