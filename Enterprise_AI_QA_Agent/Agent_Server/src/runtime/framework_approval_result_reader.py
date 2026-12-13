"""Read-only assembly of an approval's original terminal-to-asset output.

No upstream counterpart (checked: Runtime event completion, applied tool
reader, shared turn_projection, LangGraph 1.2.12 aget_state, v4 §9.2/§10.2):
native state alone omits the application's preparation and original events.
Original Verification is projected only when its frozen rules are available.
This port returns no recovery proof, result asset or write rights.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import logging

from langgraph._internal._constants import CONFIG_KEY_CHECKPOINTER

from src.application.deep_agents.native_terminal import NativeTerminalRead, collect_native_terminal
from src.application.deep_agents.result_projection import project_deep_agent_result
from src.application.models.framework_model_budget_projection import read_model_budget_material
from src.application.runtime.turn_projection import (
    project_original_completed_turn, project_deep_agent_callback_facts,
)
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_application_projection import COMMIT_KEY, _model_hash, _tool_hash
from src.runtime.framework_event_completion import (
    RuntimeEventCompletion, RuntimeCheckpointEventPrefix, completion_event_id, read_completion,
    original_checkpoint_source, read_terminal_event_materials,
)
from src.runtime.framework_message_stages import message_stage_table, validate_message_stage
from src.runtime.framework_runtime_results import RESULT_KEY, _approval_preparation, _require
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction
from src.schemas.framework_graph_input import FrameworkApprovalGraphInput
from src.schemas.framework_runtime_result import FrameworkRuntimeResult
from src.schemas.session import VerificationResult


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FrameworkApprovalResultRead:
    preparation: FrameworkApprovalGraphInput
    completion: RuntimeEventCompletion | None
    runtime_result: FrameworkRuntimeResult
    model_calls_sha256: str
    tool_jobs_sha256: str
    originals: tuple = field(repr=False)
    verification_results: list[VerificationResult] | None = None
    checkpoint_event_prefix: RuntimeCheckpointEventPrefix | None = None
    native_read: NativeTerminalRead | None = field(default=None, repr=False)


def _originals(tasks, binding, task_id, continuation, *, native=None, expected=None):
    with postgres_connect(tasks._settings) as connection, connection.cursor() as cur:
        configure_runtime_owner_transaction(cur, tasks._settings)
        current = read_approval_originals(cur, tasks, binding, task_id, continuation, allow_unsealed=True)
        if native is None:
            return current
        _require(current == expected, "Approval result original materials changed during native read")
        preparation, read, _, budget, _, _, _, _, source = current
        return read_terminal_event_materials(cur, tasks._settings, source, preparation.graph_input_asset, native, budget, read)


def read_approval_originals(cur, tasks, binding, task_id, continuation, *, allow_unsealed=False):
    """Share exact material verification with the owned sealing transaction."""
    settings = tasks._settings
    _require(continuation._settings == settings, "Approval result reader requires its shared material store")
    cur.execute(f"SELECT id,project_id::text AS project_id FROM {settings.database.postgres_session_table} WHERE id=%s FOR SHARE",
        (binding.session_id,))
    session = cur.fetchone()
    cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s FOR UPDATE", (task_id,))
    task = cur.fetchone()
    _require(session is not None and task is not None
        and task["operation"] in {"approval_resume", "approval_recover"}
        and task["session_id"] == binding.session_id and task["turn_id"] == binding.turn_id
        and task["runtime_binding"] == binding.model_dump(mode="json")
        and task["project_id"] == session["project_id"], "Approval result has no matching original task")
    cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE binding_id=%s FOR UPDATE",
        (binding.binding_id,))
    row = cur.fetchone()
    _require(row is not None, "Approval result original message stage is missing")
    stage = validate_message_stage(row["record"])
    manifest = stage.source_manifest or {}
    _require(stage.phase == "runtime_submitted" and RESULT_KEY not in manifest and COMMIT_KEY not in manifest,
        "Approval result reader requires the original unprojected asset gap")
    preparation = _approval_preparation(stage, task)
    _require(preparation is not None, "Approval result original preparation is missing")
    cur.execute(f"SELECT payload FROM {settings.database.postgres_event_table} WHERE session_id=%s AND id=%s",
        (binding.session_id, completion_event_id(binding)))
    declaration = cur.fetchone()
    _require(declaration is not None or allow_unsealed, "Approval result original event completion is missing")
    _require(task["attempt_id"] == preparation.attempt_id, "Approval result original attempt changed")
    source = original_checkpoint_source(cur, settings, binding, task, preparation.owner_epoch)
    read = None
    if declaration is not None:
        material = RuntimeEventCompletion.model_validate(declaration["payload"].get("completion"))
        _require((material.task_id, material.attempt_id, material.owner_epoch, material.worker_id)
            == (task_id, source.attempt_id, source.owner_epoch, source.worker_id),
            "Approval result event completion belongs to another original producer")
        read = read_completion(cur, settings, binding, material.native_terminal.model_dump(mode="json"))
    initial = preparation.graph_input_asset.runtime_preparation.initial_state
    prefix = initial["event_log"]
    _require(read is None or (read.event_log[:len(prefix)] == prefix and material.returned_event_offset == len(prefix) - 1),
        "Approval result preparation differs from its original invocation event boundary")
    ledger = PostgresFrameworkModelCalls(settings)
    ledger._require_binding(cur, binding)
    budget = ledger._snapshot(cur, binding)
    cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (stage.task_id,))
    root = cur.fetchone()
    _require(root is not None and root["runtime_binding"] == binding.model_dump(mode="json")
        and root["project_id"] == task["project_id"] and root["input_hash"] == stage.input_sha256
        and tasks._v2_input_hash(root["input_payload"], binding, budget.policy) == stage.input_sha256,
        "Approval result differs from its original admitted root input or budget")
    original_budget = read.event_log[-1]["payload"].get("root_model_budget") if read else None
    if read is not None and original_budget is not None:
        _require(read_model_budget_material(binding, original_budget) == budget,
            "Approval result original root model budget differs from its ledger")
    elif read is not None:
        # Preserve historical no-policy output exactly, not a fabricated
        # budget in its result summary. This is NOT automatic admission;
        # nonempty ledgers still require original captured material.
        _require(not budget.calls, "Approval result original root model budget material is missing")
    from src.runtime.framework_tool_materials import read_prepared_approval_materials, read_terminal_tool_materials
    from src.runtime.postgres_tool_job_store import _job_from_row

    materials = read_prepared_approval_materials(cur, binding, manifest["approval_graph_inputs"],
        [row for row in initial["tool_results"] if row.get("approval_id") is not None],
        continuation=continuation, pending_approval_id=preparation.approval_id)
    cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} "
        "WHERE session_id=%s AND turn_id=%s ORDER BY id FOR SHARE", (binding.session_id, binding.turn_id))
    jobs = [_job_from_row(row) for row in cur.fetchall()]
    artifact_digest = None
    if len(jobs) > len(materials):
        ordered, artifact_digest = read_terminal_tool_materials(cur, settings, source, preparation.graph_input_asset,
            jobs, tuple(materials.values()), checkpoint_id=read.completion.native_terminal.checkpoint_id if read else None)
        materials = {item.record.call_id: item for item in ordered}
    _require(len(jobs) == len(materials) >= len(initial["tool_results"])
        and {(job.id, job.call_id) for job in jobs} == {(v.record.job_id, v.record.call_id) for v in materials.values()},
        "Approval result has an unprepared business tool or missing original job")
    return (preparation, read, materials, budget,
        _model_hash(cur, settings, binding), _tool_hash(cur, settings, binding), stage.source_sha256,
        artifact_digest, source)


async def _read_native(agent, saver, source, completion):
    _require(getattr(saver, "runtime_source", None) == source,
        "Approval result native reader differs from its original bound producer")
    config = {"configurable": {"thread_id": source.binding.thread_id, CONFIG_KEY_CHECKPOINTER: saver}}
    if completion is not None:
        config["configurable"]["checkpoint_id"] = completion.native_terminal.checkpoint_id
    return await collect_native_terminal(agent, saver, config)


def _require_later_tool_events(binding, initial, events, later):
    """Authenticate post-decision work against the original acknowledged invocation suffix."""
    from src.runtime.execution_logging import governed_tool_event_payload, governed_tool_event_type

    for material in later:
        record = material.record
        calls = [(index, item) for index, item in enumerate(events)
            if index >= len(initial["event_log"]) and item["payload"].get("call_id") == record.call_id]
        _require(record.approval_id is None and [item["type"] for _, item in calls] ==
            ["tool.execution_requested", governed_tool_event_type(record.status)],
            "Later ordinary tool has no exact original request and settlement")
        for index, item in calls:
            state = {"turn_id": binding.turn_id, "trace_id": initial["trace_id"], "event_log": events[:index]}
            settled = item["type"] != "tool.execution_requested"
            expected = governed_tool_event_payload(state, item["type"], binding.runtime_kind,
                tool_key=record.tool_key, call_id=record.call_id, record=record if settled else None,
                replayed=item["payload"].get("replayed") if settled else None)
            _require(item["payload"] == expected, "Later ordinary tool differs from its original event payload")


def project_original_approval_result(preparation, source, read, native, materials):
    """One pure projection for source-only assembly and owned admission."""
    from src.application.testing.verification_service import VerificationService
    from src.schemas.framework_verification_projection import VERIFICATION_PREPARATION_KEY

    binding = source.binding
    facts = project_deep_agent_callback_facts(read.event_log, turn_id=binding.turn_id,
        returned_event_offset=read.returned_event_offset)
    root_model_budget = (read.event_log[-1]["payload"].get("root_model_budget")
        if read.completion is not None else read.checkpoint_event_prefix.root_model_budget_material)
    result = project_deep_agent_result(native.values, stage=facts.adapter_stage, subagent_events=facts.subagent_events,
        native_terminal=native.proof.model_dump(mode="json"), native_checkpoint_timestamp=native.checkpoint_timestamp,
        root_model_budget=root_model_budget,
        structured_output_version=preparation.graph_input_asset.feature_flags.get("structured_output_version"),
        summary_coverage_version=preparation.graph_input_asset.feature_flags.get("summary_coverage_version"))
    initial = preparation.graph_input_asset.runtime_preparation.initial_state
    ordered = sorted(materials.values(), key=lambda item: item.message.metadata["ordinal"])
    _require([item.record.call_id for item in ordered[:len(initial["tool_results"])]]
        == [row["call_id"] for row in initial["tool_results"]], "Approval result changed its original tool order")
    _require_later_tool_events(binding, initial, read.event_log, ordered[len(initial["tool_results"]):])
    projected = project_original_completed_turn(preparation=preparation.graph_input_asset.runtime_preparation,
        result=result, binding=binding, facts=facts, event_log=read.event_log,
        returned_event_offset=read.returned_event_offset, materials=ordered)
    state = projected.state
    # Older originals remain readable; missing rules are not an empty result.
    verifications = (VerificationService().build_results(session_id=binding.session_id, turn_id=binding.turn_id,
        trace_id=state["trace_id"], tool_results=state["tool_results"], context_bundle=state["context_bundle"])
        if VERIFICATION_PREPARATION_KEY in state["context_bundle"] else None)
    return FrameworkRuntimeResult.from_result(projected), verifications


async def read_completed_approval(tasks, binding, task_id, *, continuation, agent=None, saver=None, native_reader=None):
    """No long transaction across native I/O; recheck original facts afterwards."""
    try:
        before = await asyncio.to_thread(_originals, tasks, binding, task_id, continuation)
        preparation, read, materials, _, model_hash, tool_hash, _, _, source = before
        completion = read.completion if read else None
        if native_reader is None:
            _require(agent is not None and saver is not None, "Approval result requires its original native reader")
            native = await _read_native(agent, saver, source, completion)
        else:
            _require(agent is None and saver is None, "Approval result native reader selection is ambiguous")
            async with native_reader(preparation.graph_input_asset, source=source) as (agent, saver):
                native = await _read_native(agent, saver, source, completion)
        read = await asyncio.to_thread(_originals, tasks, binding, task_id, continuation, native=native, expected=before)
        projected, verifications = project_original_approval_result(preparation, source, read, native, materials)
        assembled = FrameworkApprovalResultRead(preparation, read.completion, projected,
            model_hash, tool_hash, before, verifications, read.checkpoint_event_prefix,
            native if read.completion is None else None)
    except Exception as exc:
        logger.warning("framework_approval_original_result_read_rejected", extra={"binding_id": binding.binding_id,
            "task_id": task_id, "error_type": type(exc).__name__})
        raise
    logger.info("framework_approval_original_result_read", extra={"binding_id": binding.binding_id,
        "task_id": task_id, "checkpoint_id": native.proof.checkpoint_id, "sealed": read.completion is not None})
    return assembled
