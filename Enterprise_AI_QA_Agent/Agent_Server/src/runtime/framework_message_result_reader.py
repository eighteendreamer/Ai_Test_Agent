"""Assemble an ordinary message from its original completed material only.

Like the approval reader this port grants no execution, sealing or successor
permission. Native I/O runs outside short material-verification transactions.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging

from src.application.deep_agents.native_terminal import NativeTerminalRead
from src.application.deep_agents.result_projection import project_deep_agent_result
from src.application.models.framework_model_budget_projection import read_model_budget_material
from src.application.runtime.turn_projection import project_deep_agent_callback_facts, project_original_completed_turn
from src.application.testing.verification_service import VerificationService
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_application_projection import COMMIT_KEY, _model_hash, _tool_hash
from src.runtime.framework_approval_result_reader import _read_native
from src.runtime.framework_event_completion import (
    RuntimeEventCompletion, RuntimeCheckpointEventPrefix, completion_event_id, read_completion,
    original_checkpoint_source, read_terminal_event_materials, invocation_event_offset,
)
from src.runtime.framework_message_recovery import MESSAGE_EXECUTIONS, _same_input, _exists
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired, message_stage_table, validate_message_stage
from src.runtime.framework_runtime_results import RESULT_KEY, _require
from src.runtime.postgres_framework_model_calls import FrameworkModelRecoveryRequired, PostgresFrameworkModelCalls
from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction
from src.runtime.postgres_tool_job_store import _job_from_row
from src.schemas.framework_graph_input import FrameworkPreparedGraphInputAsset, parse_graph_input_asset
from src.schemas.framework_runtime_result import FrameworkRuntimeResult
from src.runtime.framework_tool_materials import read_unapproved_tool_materials as _tool_materials
from src.schemas.framework_verification_projection import VERIFICATION_PREPARATION_KEY
from src.schemas.runtime_binding import RuntimeCheckpointSource
from src.schemas.session import VerificationResult


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FrameworkMessageResultRead:
    graph_input_asset: FrameworkPreparedGraphInputAsset
    source: RuntimeCheckpointSource
    completion: RuntimeEventCompletion | None
    runtime_result: FrameworkRuntimeResult
    model_calls_sha256: str
    tool_jobs_sha256: str
    originals: tuple = field(repr=False)
    verification_results: list[VerificationResult] | None = None
    checkpoint_event_prefix: RuntimeCheckpointEventPrefix | None = None
    native_read: NativeTerminalRead | None = field(default=None, repr=False)


def _originals(tasks, binding, task_id, *, native=None, expected=None):
    settings = tasks._settings
    with postgres_connect(settings) as connection, connection.cursor() as cur:
        configure_runtime_owner_transaction(cur, settings)
        current = read_terminal_message_originals(cur, tasks, binding, task_id)
        if native is None:
            return current
        _require(current == expected, "Message result original materials changed during native read")
        original, source, read, _, _, _, _, _, _, budget = current
        return read_terminal_event_materials(cur, settings, source, original, native, budget, read)


def read_terminal_message_originals(cur, tasks, binding, task_id):
    """Retain the artifact row digest across native I/O and the final admission transaction."""
    from src.runtime.framework_tool_materials import read_terminal_tool_materials

    facts = _read_message_facts(cur, tasks, binding, task_id, allow_unsealed=True)
    original, source, read, jobs, _, _, _, applied, budget = facts
    artifact_digest = None
    if len(jobs) > len(applied):
        applied, artifact_digest = read_terminal_tool_materials(cur, tasks._settings, source, original, jobs, applied,
            checkpoint_id=read.completion.native_terminal.checkpoint_id if read else None)
    return (*facts[:-2], artifact_digest, applied, budget)


def read_message_originals(cur, tasks, binding, task_id, *, allow_unsealed=False, allow_recovery_predecessor=False):
    """Pending batches can still lack native writes. Only authenticate already frozen slots here."""
    from src.runtime.framework_tool_materials import read_prepared_ordinary_materials

    facts = _read_message_facts(cur, tasks, binding, task_id, allow_unsealed=allow_unsealed,
        allow_recovery_predecessor=allow_recovery_predecessor)
    original, source, read, _, _, _, _, applied, budget = facts
    ordinary = read_prepared_ordinary_materials(cur, tasks._settings, source, original,
        checkpoint_id=read.completion.native_terminal.checkpoint_id if read else None)
    return (*facts[:-2], (*applied, *ordinary), budget)


def _read_message_facts(cur, tasks, binding, task_id, *, allow_unsealed=False, allow_recovery_predecessor=False):
    """Share exact material verification with the separate admission transaction."""
    settings = tasks._settings
    cur.execute(f"SELECT id,project_id::text AS project_id FROM {settings.database.postgres_session_table} WHERE id=%s FOR SHARE", (binding.session_id,))
    session = cur.fetchone()
    cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s FOR UPDATE", (task_id,))
    task = cur.fetchone()
    _require(session is not None and task is not None and task["operation"] in MESSAGE_EXECUTIONS
        and task["session_id"] == binding.session_id and task["turn_id"] == binding.turn_id
        and task["runtime_binding"] == binding.model_dump(mode="json") and task["project_id"] == session["project_id"],
        "Message result has no matching original producer")
    cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE binding_id=%s FOR UPDATE", (binding.binding_id,))
    row = cur.fetchone()
    _require(row is not None, "Message result original stage is missing")
    stage = validate_message_stage(row["record"])
    manifest = stage.source_manifest or {}
    recovery = stage.recoveries[-1] if stage.recoveries else None
    linked_predecessor = (allow_recovery_predecessor and recovery is not None
        and recovery.resume_phase == "native_continuing" and recovery.predecessor_task_id == task_id
        and recovery.predecessor_attempt_id == task["attempt_id"] and stage.current_task_id == recovery.task_id)
    selected_source = (recovery.pending_source if recovery is not None and stage.schema_version >= 52 else None)
    selected_producer = (allow_recovery_predecessor and selected_source is not None
        and selected_source.binding == binding and selected_source.task_id == task_id
        and selected_source.attempt_id == task["attempt_id"]
        and task_id in {stage.task_id, *(link.task_id for link in stage.recoveries[:-1])})
    linked_predecessor = linked_predecessor or selected_producer
    if (allow_recovery_predecessor and not selected_producer and stage.schema_version >= 49 and task_id == stage.task_id
        and stage.recoveries and stage.recoveries[0].predecessor_task_id == task_id
        and stage.recoveries[0].predecessor_attempt_id == task["attempt_id"]):
        first = stage.recoveries[0]
        # A claimed successor may die before adopting/writing the graph. Its
        # attempt is a recovery predecessor, never a new checkpoint producer.
        linked_predecessor = all(link.resume_phase == "native_continuing"
            and (link.native_pending_proof, link.pending_sha256, link.pending_sha256_version,
                link.model_calls_sha256, link.source_sha256, link.execution_sha256)
            == (first.native_pending_proof, first.pending_sha256, first.pending_sha256_version,
                first.model_calls_sha256, first.source_sha256, first.execution_sha256)
            for link in stage.recoveries)
    _require(stage.phase == "runtime_submitted" and RESULT_KEY not in manifest and COMMIT_KEY not in manifest
        and (stage.current_task_id == task_id or task["operation"] == "manual_resume" or linked_predecessor),
        "Message result reader requires its original unprojected asset gap")
    raw_graph = manifest.get("graph_input_asset")
    if task["operation"] == "manual_resume":
        from src.schemas.framework_graph_input import FrameworkPauseResumeGraphInput

        raw_pause = (manifest.get("pause_resume_graph_inputs") or {}).get(task_id)
        _require(raw_pause is not None, "Pause result reader has no invocation preparation")
        original_pause = FrameworkPauseResumeGraphInput.model_validate(raw_pause)
        _require((original_pause.task_id, original_pause.attempt_id) == (task_id, task["attempt_id"]),
            "Pause result reader preparation owner changed")
        raw_graph = original_pause.graph_input_asset.model_dump(mode="json")
    original = parse_graph_input_asset(raw_graph)
    _require(isinstance(original, FrameworkPreparedGraphInputAsset)
        and original.runtime_preparation.identity.binding == binding,
        "Message result original application preparation is missing or foreign")
    initial = original.runtime_preparation.initial_state
    _require((task["operation"] == "manual_resume" or not initial["tool_results"])
        and not initial["pending_approvals"],
        "Message result cannot replace an approval invocation preparation")
    cur.execute(f"SELECT payload FROM {settings.database.postgres_event_table} WHERE session_id=%s AND id=%s",
        (binding.session_id, completion_event_id(binding)))
    declaration = cur.fetchone()
    _require(declaration is not None or allow_unsealed, "Message result original event completion is missing")
    source_epoch = stage.owner_epoch
    if allow_recovery_predecessor and linked_predecessor and stage.schema_version >= 50:
        from src.runtime.postgres_runtime_owner import runtime_owner_table

        first = stage.recoveries[0]
        # The frozen checkpoint producer is independent of stage adoption.
        # Validate the adopted owner against its durable admission/runtime row;
        # the native reader below still verifies the original producer itself.
        producer = ((selected_source.attempt_id, selected_source.owner_epoch) if selected_producer
            else (first.predecessor_attempt_id, first.predecessor_owner_epoch))
        known_owners = {(link.predecessor_attempt_id, link.predecessor_owner_epoch)
            for link in stage.recoveries}
        cur.execute(f"SELECT task_id,attempt_id,owner_epoch FROM {runtime_owner_table(settings)} "
            "WHERE binding_id=%s", (binding.binding_id,))
        execution_owner = cur.fetchone()
        if execution_owner is not None and execution_owner["task_id"] in {link.task_id for link in stage.recoveries}:
            known_owners.add((execution_owner["attempt_id"], execution_owner["owner_epoch"]))
        _require((stage.owner_attempt_id, stage.owner_epoch) in known_owners
            and task["attempt_id"] == producer[0], "Native pending stage adoption has no admitted owner lineage")
        source_epoch = producer[1]
    else:
        _require(stage.owner_attempt_id == task["attempt_id"], "Message result original attempt changed")
    source = original_checkpoint_source(cur, settings, binding, task, source_epoch)
    read = None
    if declaration is not None:
        material = RuntimeEventCompletion.model_validate(declaration["payload"].get("completion"))
        _require((material.task_id, material.attempt_id, material.owner_epoch, material.worker_id)
            == (task_id, source.attempt_id, source.owner_epoch, source.worker_id),
            "Message result event completion belongs to another original producer")
        read = read_completion(cur, settings, binding, material.native_terminal.model_dump(mode="json"))
        _require(read.event_log[:len(initial["event_log"])] == initial["event_log"]
            and material.returned_event_offset == invocation_event_offset(original),
            "Message result original preparation differs from its invocation event boundary")
    ledger = PostgresFrameworkModelCalls(settings)
    ledger._require_binding(cur, binding)
    try:
        budget = ledger._snapshot(cur, binding)
    except FrameworkModelRecoveryRequired as exc:
        logger.warning("framework_message_original_ledger_rejected", extra={
            "task_id": task_id, "binding_id": binding.binding_id, "error_type": type(exc).__name__})
        raise FrameworkMessageStageRecoveryRequired("Original message ledger requires reconciliation") from exc
    cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (stage.task_id,))
    root = cur.fetchone()
    if task["operation"] == "manual_resume":
        from src.runtime.framework_message_stages import require_pause_resume_link

        link = require_pause_resume_link(stage, task)
        # The durable pause chain binds the immediate predecessor. Its
        # origin, rather than every continuation's parent, is the message root.
        _require(root is not None and link.intent.origin_task_id == root["id"]
            and task["project_id"] == root["project_id"],
            "Pause result original producer is not bound to its message root")
    else:
        _same_input(stage, root, task, binding)
    _require(tasks._v2_input_hash(root["input_payload"], binding, budget.policy) == stage.input_sha256,
        "Message result original input or budget changed")
    if read is not None:
        original_budget = read.event_log[-1]["payload"].get("root_model_budget")
        _require(read_model_budget_material(binding, original_budget) == budget if original_budget is not None else not budget.calls,
            "Message result original root model budget differs from its ledger or is missing")
    jobs = []
    if _exists(cur, settings.database.postgres_tool_job_table):
        cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} WHERE session_id=%s AND turn_id=%s ORDER BY id",
            (binding.session_id, binding.turn_id))
        jobs = [_job_from_row(row) for row in cur.fetchall()]
    else:
        # Same optional-store contract as _tool_hash. Native business tool
        # material still requires a matching settled Job below, never []
        # as permission to omit an execution that actually happened.
        logger.debug("framework_message_original_tool_store_absent", extra={"binding_id": binding.binding_id,
            "task_id": task_id})
    applied = ()
    records = [record for record in initial["tool_results"] if record.get("approval_id") is not None]
    if records:
        from src.application.runtime.tool_job_service import ToolJobService
        from src.runtime.framework_approval_continuation import FrameworkApprovalContinuation
        from src.runtime.framework_tool_materials import read_prepared_approval_materials
        from src.runtime.postgres_tool_job_store import PostgresToolJobStore

        continuation = FrameworkApprovalContinuation(settings, sessions=tasks._sessions,
            jobs=ToolJobService(PostgresToolJobStore(settings)))
        applied = tuple(read_prepared_approval_materials(cur, binding, manifest.get("approval_graph_inputs", {}),
            records, continuation=continuation).values())
    from src.application.models.framework_model_budget_projection import model_call_records_sha256

    # A source-only pending read must preserve unsent/unsettled facts. The
    # final application receipt still requires all-completed via _model_hash;
    # pending admission independently verifies its exact selected model phase.
    model_hash = model_call_records_sha256(budget) if allow_unsealed else _model_hash(cur, settings, binding)
    return (original, source, read, jobs, model_hash, _tool_hash(cur, settings, binding),
        stage.source_sha256, applied, budget)

def project_original_message_result(original, source, read, native, jobs, *, applied_materials=()):
    """Same deterministic projection for a read and its owned admission recheck."""
    binding = source.binding
    materials = _tool_materials(original, binding, native.values.get("messages", []), jobs,
        applied_materials=applied_materials)
    facts = project_deep_agent_callback_facts(read.event_log, turn_id=binding.turn_id,
        returned_event_offset=read.returned_event_offset)
    root_model_budget = (read.event_log[-1]["payload"].get("root_model_budget")
        if read.completion is not None else read.checkpoint_event_prefix.root_model_budget_material)
    result = project_deep_agent_result(native.values, stage=facts.adapter_stage, subagent_events=facts.subagent_events,
        native_terminal=native.proof.model_dump(mode="json"), native_checkpoint_timestamp=native.checkpoint_timestamp,
        root_model_budget=root_model_budget, structured_output_version=original.feature_flags.get("structured_output_version"),
        summary_coverage_version=original.feature_flags.get("summary_coverage_version"))
    projected = project_original_completed_turn(preparation=original.runtime_preparation, result=result,
        binding=binding, facts=facts, event_log=read.event_log,
        returned_event_offset=read.returned_event_offset, materials=materials)
    state = projected.state
    verifications = (VerificationService().build_results(session_id=binding.session_id, turn_id=binding.turn_id,
        trace_id=state["trace_id"], tool_results=state["tool_results"], context_bundle=state["context_bundle"])
        if VERIFICATION_PREPARATION_KEY in state["context_bundle"] else None)
    return FrameworkRuntimeResult.from_result(projected), verifications


async def read_completed_message(tasks, binding, task_id, *, native_reader):
    try:
        before = await asyncio.to_thread(_originals, tasks, binding, task_id)
        original, source, read, jobs, model_hash, tool_hash, _, _, applied, _ = before
        async with native_reader(original, source=source) as (agent, saver):
            native = await _read_native(agent, saver, source, read.completion if read else None)
        read = await asyncio.to_thread(_originals, tasks, binding, task_id, native=native, expected=before)
        projected, verifications = project_original_message_result(original, source, read, native, jobs,
            applied_materials=applied)
        assembled = FrameworkMessageResultRead(original, source, read.completion, projected,
            model_hash, tool_hash, before, verifications, read.checkpoint_event_prefix,
            native if read.completion is None else None)
    except Exception as exc:
        logger.warning("framework_message_original_result_read_rejected", extra={"binding_id": binding.binding_id,
            "task_id": task_id, "error_type": type(exc).__name__})
        raise
    logger.info("framework_message_original_result_read", extra={"binding_id": binding.binding_id,
        "task_id": task_id, "checkpoint_id": native.proof.checkpoint_id, "sealed": read.completion is not None,
        "returned_event_offset": read.returned_event_offset})
    return assembled
