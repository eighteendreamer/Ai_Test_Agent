"""Read root tool/model and paused child pending originals; never admit or run a graph.

No upstream counterpart (checked: message result reader, native_pending,
ToolGovernanceService terminal replay, v4 §10.1): unfinished SDK tasks do not
prove domain settlement. Match the pre-effect SDK identities to actual Jobs;
reuse the original input, ACK prefix, budget and tool projection verifiers.
"""
from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
from dataclasses import asdict, dataclass, field, replace
import logging
from typing import Any, Literal

from langchain.agents.middleware.types import ModelResponse
from langchain_core.messages import AIMessage, ToolMessage, messages_from_dict, messages_to_dict
from pydantic import ValidationError

from src.application.deep_agents.native_pending import (
    NativeCompletedSubagentRead, NativePendingRead, checkpoint_ancestor_positions,
    collect_native_pending, read_completed_subagents, read_native_pending_original,
)
from src.application.deep_agents.native_terminal import _require
from src.application.models.framework_model_budget_projection import read_model_budget_material
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_event_completion import (
    RuntimeCheckpointEventPrefix, RuntimeEventReference, read_checkpoint_event_prefix,
    read_pending_tool_event_tail, read_paused_subagent_event_tail,
)
from src.runtime.framework_message_result_reader import read_message_originals
from src.runtime.framework_message_stages import (
    FrameworkMessageStageRecoveryRequired, message_stage_table, validate_message_stage,
)
from src.runtime.framework_tool_materials import read_projected_job_outputs, read_unapproved_tool_materials
from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction
from src.schemas.framework_approval import framework_tool_call_id, approval_value_hash
from src.schemas.framework_graph_input import FRAMEWORK_SUBAGENT_PAUSE_KEY, FrameworkPreparedGraphInputAsset
from src.schemas.framework_native_task import CHILD_EXECUTION_KEY, FrameworkNativeToolTask, NATIVE_TASK_KEY
from src.schemas.framework_model_call import FrameworkModelCallRecord, FrameworkModelEvidenceUpload
from src.schemas.framework_tool_projection import TOOL_PROJECTION_KEY, parse_tool_projection
from src.schemas.runtime_binding import RuntimeCheckpointSource
from src.schemas.tool_job import ToolJobRecord


logger = logging.getLogger(__name__)
SETTLED_TOOL_STATUSES = frozenset({"completed", "partial", "failed", "denied", "cancelled"})


@dataclass(frozen=True)
class FrameworkSettledModelPendingRead:
    graph_input_asset: FrameworkPreparedGraphInputAsset
    source: RuntimeCheckpointSource
    native_read: NativePendingRead
    model_call: FrameworkModelCallRecord
    response: ModelResponse = field(repr=False)
    checkpoint_event_prefix: RuntimeCheckpointEventPrefix
    event_log: list[dict] = field(repr=False)
    execution_authority: Literal[False] = False


def require_settled_pending_model_call(binding, source, native, prefix_budget, budget, *,
                                       allow_ready=False, allow_unreserved=False, reservation_producers=()):
    """Identify the exact pending root call, or prove that none was reserved.

    No upstream counterpart (checked: native_pending, settled tools reader,
    graph-position-v1, v4 §6.2/§10.1): SDK tasks cannot prove this ledger's
    physical producer or whether a request completed. This returns read facts.
    """
    from src.application.models.framework_model_call_policy import graph_model_logical_call_id

    snapshot = native.snapshot
    _require(snapshot.next == ("model",) and len(snapshot.tasks) == 1
        and not snapshot.interrupts, "Settled model originals require one pending root model task")
    task = snapshot.tasks[0]
    _require(task.name == "model" and task.error is None and task.result is None
        and not task.interrupts and task.state is None,
        "Settled model pending task has errors, child state, interrupts or an existing result")
    before = {call.intent.attempt_id: call for call in prefix_budget.calls}
    current = {call.intent.attempt_id: call for call in budget.calls}
    logical = graph_model_logical_call_id(binding, branch_id="root",
        checkpoint_namespace=f"{task.name}:{task.id}",
        task_id=task.id, purpose="agent")
    if allow_unreserved and prefix_budget == budget:
        _require(all(item.phase == "completed" and item.intent.position_version == 1
            and item.intent.logical_call_id != logical for item in budget.calls),
            "Unreserved model task conflicts with its checkpoint ledger")
        return None
    _require(prefix_budget.policy == budget.policy and len(before) == len(prefix_budget.calls)
        and len(current) == len(budget.calls) and len(current) == len(before) + 1
        and all(current.get(key) == value for key, value in before.items()),
        "Settled model ledger has no unique unchanged checkpoint prefix")
    additions = [value for key, value in current.items() if key not in before]
    _require(len(additions) == 1, "Settled model ledger has no unique pending position")
    call, = additions
    intent = call.intent
    if intent.purpose == "summary":
        _require(intent.summary_source_message_ids is not None and intent.summary_source_sha256 is not None,
            "Summary model response has no graph source proof")
        messages = native.snapshot.values.get("messages", [])
        rows = messages_to_dict(messages)
        by_id = {row["data"].get("id"): row for row in rows}
        _require(intent.summary_source_message_ids is not None
            and all(item in by_id for item in intent.summary_source_message_ids),
            "Summary model response has no exact native source messages")
        source_rows = [by_id[item] for item in intent.summary_source_message_ids]
        source_sha256 = hashlib.sha256(
            json.dumps(source_rows, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        _require(source_sha256 == intent.summary_source_sha256,
            "Summary model response source messages differ from native checkpoint")
        logical = graph_model_logical_call_id(binding, branch_id="root",
            checkpoint_namespace=f"{task.name}:{task.id}", task_id=task.id, purpose="summary")
    # Fixed SDK _algo.py injects a task-scoped namespace into ExecutionInfo;
    # native_interrupts._execution_info validates the same rule for tools.
    ready = allow_ready and call.phase == "ready"
    source_owner = (source.task_id, source.attempt_id, source.owner_epoch)
    call_owner = (call.owner_task_id, call.owner_attempt_id, call.owner_epoch)
    if (ready or (allow_ready and call.phase == "completed")) and call.reservation_transfers:
        first_predecessor = call.reservation_transfers[0].predecessor
        call_owner = (first_predecessor.owner_task_id, first_predecessor.owner_attempt_id,
            first_predecessor.owner_epoch)
    owner_matches_source = call_owner == source_owner or (
        (ready or (allow_ready and call.phase == "completed"))
        and call_owner in reservation_producers)
    _require(all(item.phase == "completed" for item in prefix_budget.calls)
        and call.binding_id == binding.binding_id and (call.phase == "completed" or ready)
        and owner_matches_source
        and intent.position_version == 1 and intent.branch_id == "root" and intent.parent_branch_id is None
        and intent.purpose in {"agent", "summary"} and intent.logical_call_id == logical
        and budget.policy.model_config_fingerprints.get(intent.model_key) == intent.model_config_fingerprint
        and (ready or call.request is not None) and (ready or call.settled_response_id is not None),
        "Settled model response has no exact completed pending-task producer")
    if ready:
        from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

        PostgresFrameworkModelCalls._require_unsent_reservation(call)
        return call
    selected = [item for item in call.response_observations if item.observation_id == call.settled_response_id]
    _require(len(selected) == 1 and selected[0].response_kind == "langchain_messages",
        "Settled pending model has no unique selected graph response")
    return call


def require_settled_pending_subagent_model_call(
        binding, source, child_pending, budget, *,
        model_task_id: str, branch_name: str, checkpoint_namespace: str,
        allow_ready: bool = False):
    """Identify one exact child model call without granting continuation."""
    from src.application.models.framework_model_call_policy import (
        graph_branch_lineage, graph_model_checkpoint_namespace, graph_model_logical_call_id,
    )

    _require(child_pending.execution_authority is False
        and child_pending.checkpoint_namespace == graph_model_checkpoint_namespace(
            checkpoint_namespace=checkpoint_namespace, task_id=model_task_id),
        "Child model pending position is not bound to its graph namespace")
    branch_id, parent_branch_id = graph_branch_lineage(
        branch_name=branch_name, checkpoint_namespace=checkpoint_namespace)
    logical = graph_model_logical_call_id(binding, branch_id=branch_id,
        checkpoint_namespace=checkpoint_namespace, task_id=model_task_id, purpose="subagent")
    matching = [call for call in budget.calls if call.intent.logical_call_id == logical]
    _require(len(matching) == 1, "Child model ledger has no unique attempt for its native position")
    call, = matching
    intent = call.intent
    ready = allow_ready and call.phase == "ready"
    source_owner = (source.task_id, source.attempt_id, source.owner_epoch)
    call_owner = (call.owner_task_id, call.owner_attempt_id, call.owner_epoch)
    _require(call.binding_id == binding.binding_id and (call.phase == "completed" or ready)
        and call_owner == source_owner
        and intent.position_version == 1 and intent.branch_id == branch_id
        and intent.purpose == "subagent" and intent.parent_branch_id == parent_branch_id
        and intent.checkpoint_namespace == checkpoint_namespace
        and intent.logical_call_id == logical
        and budget.policy.model_config_fingerprints.get(intent.model_key) == intent.model_config_fingerprint
        and (ready or call.request is not None) and (ready or call.settled_response_id is not None),
        "Child model response has no exact completed native producer")
    if ready:
        from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

        PostgresFrameworkModelCalls._require_unsent_reservation(call)
        return call
    selected = [item for item in call.response_observations
        if item.observation_id == call.settled_response_id]
    _require(len(selected) == 1 and selected[0].response_kind == "langchain_messages",
        "Child model response has no unique selected graph response")
    return call


@dataclass(frozen=True)
class FrameworkSettledSubagentModelRead:
    model_call: FrameworkModelCallRecord
    response: ModelResponse = field(repr=False)
    checkpoint_namespace: str
    model_task_id: str
    native_message_sha256: str
    execution_authority: Literal[False] = False


@dataclass(frozen=True)
class FrameworkPausedSubagentOriginalRead:
    root_native_read: NativePendingRead
    child_pending: Any
    checkpoint_event_prefix: RuntimeCheckpointEventPrefix
    event_log: tuple[dict[str, Any], ...]
    event_references: tuple[RuntimeEventReference, ...]
    subagent_events: tuple[dict[str, Any], ...]
    original_sha256: str
    source: RuntimeCheckpointSource | None = None
    execution_authority: Literal[False] = False
    domain_originals: dict[str, Any] | None = field(default=None, repr=False)
    completed_children: tuple[NativeCompletedSubagentRead, ...] = field(default=(), repr=False)

    @property
    def has_pause_projection(self):
        from src.application.runtime.turn_projection import acknowledged_child_pause_events

        return bool(acknowledged_child_pause_events(self.event_log))


def read_paused_subagent_pending_original(
        cur, tasks, source, root_pending, child_pending, preparation):
    """Read root/child checkpoints and their durable paused callback in one transaction."""
    from src.application.deep_agents.native_pending import (
        read_native_subagent_pending_original, validate_native_subagent_callback_position,
    )
    from src.application.runtime.turn_projection import project_deep_agent_checkpoint_callback_facts

    settings = tasks._settings
    checked_child = read_native_subagent_pending_original(
        cur, settings, source, root_pending.proof, child_pending, preparation)
    event_log = read_checkpoint_event_prefix(cur, settings, source, preparation, root_pending)
    prefix = RuntimeCheckpointEventPrefix.model_validate(root_pending.checkpoint_event_prefix)
    tail_events, tail_references = read_paused_subagent_event_tail(
        cur, settings, source, prefix, root_pending, checked_child,
        prefix_event_log=event_log, preparation=preparation)
    event_log = [*event_log, *tail_events]
    facts = project_deep_agent_checkpoint_callback_facts(preparation.runtime_preparation,
        event_log=event_log, returned_event_offset=prefix.returned_event_offset)
    callbacks = tuple(item for item in facts.subagent_events
        if item.get("checkpoint_namespace") == checked_child.checkpoint_namespace)
    checked_callbacks = validate_native_subagent_callback_position(
        source.binding, root_pending, checked_child, callbacks)
    completed_children = read_completed_subagents(cur, settings, source, preparation, root_pending,
        [item for item in facts.subagent_events
            if item.get("checkpoint_namespace") != checked_child.checkpoint_namespace])
    rechecked_child = read_native_subagent_pending_original(
        cur, settings, source, root_pending.proof, checked_child, preparation)
    _require(rechecked_child == checked_child,
        "Native child checkpoint changed while verifying its original paused callback")
    event_references = (*prefix.events, *tail_references)
    read = FrameworkPausedSubagentOriginalRead(root_native_read=root_pending,
        child_pending=checked_child, checkpoint_event_prefix=prefix, event_log=tuple(deepcopy(event_log)),
        event_references=event_references, subagent_events=deepcopy(checked_callbacks),
        original_sha256="", source=source, completed_children=completed_children)
    original_sha256 = _paused_subagent_original_sha256(read)
    logger.info("framework_paused_subagent_original_read", extra={
        "binding_id": source.binding.binding_id, "task_id": source.task_id,
        "root_checkpoint_id": root_pending.proof.checkpoint_id,
        "child_checkpoint_id": checked_child.checkpoint_id,
        "checkpoint_namespace": checked_child.checkpoint_namespace,
        "callback_count": len(checked_callbacks)})
    return replace(read, original_sha256=original_sha256)


def _paused_subagent_original_sha256(read):
    """Rebuild the original digest; frozen dataclasses can contain mutable payloads."""
    source = read.source
    child = read.child_pending
    value = {
        "scope": "paused_subagent_checkpoint_callback_original",
        "binding": source.binding.model_dump(mode="json"),
        "source": source.model_dump(mode="json"),
        "root_pending": read.root_native_read.proof.model_dump(mode="json"),
        "child_checkpoint_id": child.checkpoint_id,
        "child_checkpoint_sha256": child.checkpoint_sha256,
        "child_snapshot_sha256": child.snapshot_sha256,
        "child_pending_writes_sha256": child.pending_writes_sha256,
        "checkpoint_event_prefix": read.checkpoint_event_prefix.model_dump(mode="json"),
        "event_references": [item.model_dump(mode="json") for item in read.event_references],
        "event_log_sha256": approval_value_hash(list(read.event_log)),
        "subagent_events": list(read.subagent_events),
    }
    if read.domain_originals is not None:
        value["domain_originals"] = read.domain_originals
    if read.completed_children:
        value["completed_children"] = [item.proof() for item in read.completed_children]
    return approval_value_hash(value)


def _child_model_history(namespace, head, parents, writes, expected_tasks, messages):
    """Bind sequential child model tasks to their consumed ancestor writes.

    As in framework_consistent_backup._read_backup_closure, follow the exact
    parent chain. Neither ledger timestamps nor task/checkpoint IDs order it.
    """
    ancestors = checkpoint_ancestor_positions(head, parents)
    positions = {}
    by_task = {}
    for physical, checkpoint, task, values in writes:
        _require(physical == namespace and checkpoint in ancestors and checkpoint != head
            and task in expected_tasks and positions.setdefault(task, checkpoint) == checkpoint,
            "Child model writes are outside their consumed native position")
        by_task.setdefault(task, []).extend(item for item in values if isinstance(item, AIMessage))
    _require(set(by_task) == expected_tasks and all(by_task.values())
        and len(set(positions.values())) == len(expected_tasks),
        "Child model tasks do not have distinct original AI writes")
    ordered = {task: by_task[task] for task in sorted(positions,
        key=lambda task: ancestors[positions[task]], reverse=True)}
    _require([item for values in ordered.values() for item in values]
        == [item for item in messages if isinstance(item, AIMessage)],
        "Child model writes differ from the complete ordered child AI history")
    return ordered


def _read_child_model_history(cur, settings, binding, child_pending, budget):
    from psycopg import sql
    from src.application.deep_agents.checkpoint_provider import checkpoint_serializer

    prefix = child_pending.checkpoint_namespace + "|model:"
    task_ids = [call.intent.checkpoint_namespace[len(prefix):] for call in budget.calls
        if (call.intent.checkpoint_namespace or "").startswith(prefix)]
    _require(len(set(task_ids)) == len(task_ids) and all(task and "|" not in task for task in task_ids),
        "Child model ledger has ambiguous native task positions")
    namespace = binding.checkpoint_namespace + "|" + child_pending.checkpoint_namespace
    schema = settings.deep_agents.checkpoint_schema
    cur.execute(sql.SQL("SELECT checkpoint_id,parent_checkpoint_id FROM {} "
        "WHERE thread_id=%s AND checkpoint_ns=%s").format(sql.Identifier(schema, "checkpoints")),
        (binding.thread_id, namespace))
    parents = {row["checkpoint_id"]: row["parent_checkpoint_id"] for row in cur.fetchall()}
    cur.execute(sql.SQL("SELECT checkpoint_ns,checkpoint_id,task_id,type,blob FROM {} "
        "WHERE thread_id=%s AND task_id=ANY(%s) AND channel='messages' "
        "ORDER BY task_id,idx").format(sql.Identifier(schema, "checkpoint_writes")),
        (binding.thread_id, task_ids))
    serde = checkpoint_serializer()
    writes = []
    for row in cur.fetchall():
        value = serde.loads_typed((row["type"], bytes(row["blob"])))
        writes.append((row["checkpoint_ns"], row["checkpoint_id"], row["task_id"],
            value if isinstance(value, list) else [value]))
    return _child_model_history(namespace, child_pending.checkpoint_id, parents, writes,
        set(task_ids), child_pending.snapshot.values.get("messages", []))


def _read_child_response(evidence, binding, candidate):
    from src.application.models.framework_model_call_policy import (
        canonical_model_input, decode_completed_graph_response,
    )

    if candidate.phase != "completed" or candidate.request is None or candidate.settled_response_id is None:
        raise FrameworkMessageStageRecoveryRequired("Child model has no settled original request and response")
    request_payload = evidence.read_sync(candidate.request)
    _require(hashlib.sha256(canonical_model_input(request_payload)).hexdigest()
        == candidate.intent.request_sha256
        and isinstance(request_payload, dict)
        and request_payload.get("configuration_fingerprint") == candidate.intent.model_config_fingerprint
        and isinstance(request_payload.get("messages"), list)
        and isinstance(request_payload.get("tools"), list)
        and isinstance(request_payload.get("options"), dict),
        "Child model request evidence differs from its original intent")
    selected, = [item for item in candidate.response_observations
        if item.observation_id == candidate.settled_response_id]
    payload = evidence.read_response_sync(binding, candidate.intent, selected.response)
    response = decode_completed_graph_response(payload, candidate.usage)
    response_ai_messages = [message for message in response.result if isinstance(message, AIMessage)]
    _require(response_ai_messages, "Child settled model response has no AI message")
    return response, response_ai_messages


async def read_settled_pending_subagent_original(
        tasks, binding, source, root_proof, child_pending, preparation, *,
        model_task_id: str, branch_name: str, checkpoint_namespace: str, evidence):
    """Read one completed child response and recheck it against original child writes.

    No upstream counterpart (checked: pinned LangGraph task writes, model-call
    evidence reader, v4 §8.2/§10.1): the selected provider response is an
    application asset, while model-task writes live under the child graph's
    parent namespace. Both must resolve to the same native task identity.
    """
    from src.application.models.framework_model_call_policy import graph_model_checkpoint_namespace

    _require(graph_model_checkpoint_namespace(checkpoint_namespace=checkpoint_namespace,
        task_id=model_task_id) == child_pending.checkpoint_namespace,
        "Child model task does not belong to the pending graph namespace")
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

    ledger = PostgresFrameworkModelCalls(tasks._settings)
    before = await ledger.snapshot(binding)
    candidate = require_settled_pending_subagent_model_call(
        binding, source, child_pending, before, model_task_id=model_task_id,
        branch_name=branch_name, checkpoint_namespace=checkpoint_namespace)
    response, response_ai_messages = await asyncio.to_thread(
        _read_child_response, evidence, binding, candidate)

    from src.application.deep_agents.native_pending import (
        read_native_subagent_pending_original,
    )
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction

    settings = tasks._settings
    with postgres_connect(settings) as connection, connection.cursor() as cur:
        configure_runtime_owner_transaction(cur, settings)
        checked_child = read_native_subagent_pending_original(
            cur, settings, source, root_proof, child_pending, preparation)
        checked_budget = ledger._snapshot(cur, binding)
        checked_call = require_settled_pending_subagent_model_call(
            binding, source, checked_child, checked_budget,
            model_task_id=model_task_id, branch_name=branch_name,
            checkpoint_namespace=checkpoint_namespace)
        _require(checked_child == child_pending and checked_call == candidate,
            "Child model ledger or native checkpoint changed while reading evidence")
        history = _read_child_model_history(cur, settings, binding, checked_child, checked_budget)
        _require(history.get(model_task_id) == response_ai_messages,
            "Settled child response differs from its exact original model writes")
        digest = approval_value_hash(messages_to_dict(response_ai_messages))
    logger.info("framework_child_model_original_read", extra={
        "binding_id": binding.binding_id, "model_attempt_id": candidate.intent.attempt_id,
        "checkpoint_namespace": checkpoint_namespace, "model_task_id": model_task_id,
        "child_checkpoint_id": child_pending.checkpoint_id})
    return FrameworkSettledSubagentModelRead(model_call=candidate, response=response,
        checkpoint_namespace=checkpoint_namespace, model_task_id=model_task_id,
        native_message_sha256=digest)


def _assemble_settled_model_originals(cur, tasks, binding, task_id, before, native, *,
                                    allow_recovery_predecessor=False):
    current = read_message_originals(cur, tasks, binding, task_id, allow_unsealed=True,
        allow_recovery_predecessor=allow_recovery_predecessor)
    _require(current == before, "Settled model originals changed during native or object reads")
    original, source, completion, jobs, _, _, _, _, budget = current
    checked = read_native_pending_original(cur, tasks._settings, source, native.proof, original)
    _require(checked == native and completion is None,
        "Settled model native head or pending writes changed")
    events = read_checkpoint_event_prefix(cur, tasks._settings, source, original, native)
    prefix = RuntimeCheckpointEventPrefix.model_validate(native.checkpoint_event_prefix)
    _require(prefix.schema_version in {2, 3} and prefix.root_model_budget_material is not None,
        "Settled model checkpoint has no original root budget")
    prefix_budget = read_model_budget_material(binding, prefix.root_model_budget_material)
    cur.execute(f"SELECT record FROM {message_stage_table(tasks._settings)} WHERE binding_id=%s",
        (binding.binding_id,))
    stage = validate_message_stage(cur.fetchone()["record"])
    reservation_producers = {
        (next_link.predecessor_task_id, next_link.predecessor_attempt_id, next_link.predecessor_owner_epoch)
        for previous, next_link in zip(stage.recoveries, stage.recoveries[1:])
        if previous.pending_sha256_version == 7 and previous.pending_source == source
        and previous.native_pending_proof == native.proof.model_dump(mode="json")
        and previous.task_id == next_link.predecessor_task_id
    }
    previous = stage.recoveries[-1] if stage.recoveries else None
    if (previous is not None and previous.pending_sha256_version == 7 and previous.pending_source == source
        and previous.native_pending_proof == native.proof.model_dump(mode="json")
        and previous.task_id == stage.current_task_id):
        reservation_producers.add((previous.task_id, stage.owner_attempt_id, stage.owner_epoch))
    call = require_settled_pending_model_call(binding, source, native, prefix_budget, budget,
        allow_ready=True, allow_unreserved=True, reservation_producers=reservation_producers)
    request_upload = None
    if call is not None and (call.phase == "ready" or call.reservation_transfers):
        from src.runtime.postgres_framework_model_calls import (
            FrameworkModelRecoveryRequired, PostgresFrameworkModelCalls,
        )

        ledger = PostgresFrameworkModelCalls(tasks._settings)
        try:
            ledger._require_request_upload_binding(cur, call)
        except FrameworkModelRecoveryRequired as exc:
            raise FrameworkMessageStageRecoveryRequired(
                "Unattached model request upload requires reconciliation") from exc
        if call.request is not None and call.reservation_transfers:
            cur.execute(f"SELECT upload_id, record FROM {ledger.uploads_table} WHERE binding_id=%s "
                "AND attempt_id=%s AND record->>'stage'='request'", (call.binding_id, call.intent.attempt_id))
            rows = cur.fetchall()
            if len(rows) == 1:
                row = rows[0]
                upload = ledger._decode_evidence_upload(row["record"], binding=binding, call=call,
                    attempt_id=call.intent.attempt_id, upload_id=row["upload_id"])
                if upload.target == call.request:
                    request_upload = upload
    _require(all(job.status.value in SETTLED_TOOL_STATUSES and job.completed_at is not None for job in jobs),
        "Settled model checkpoint still has an unsettled tool effect")
    outputs, artifacts_hash, objects_hash = read_projected_job_outputs(cur, tasks._settings, jobs,
        include_artifact_digest=True, verify_external_objects=True)
    # A model boundary already includes completed tool replay callbacks.
    # The tools-pending reader validates an unfinished batch's callback
    # tail, so it cannot be used to reinterpret this complete ACK prefix.
    cur.execute(f"SELECT 1 FROM {tasks._settings.database.postgres_event_table} "
        "WHERE session_id=%s AND payload->>'turn_id'=%s AND payload ? 'step' "
        "AND event_sequence>%s LIMIT 1",
        (binding.session_id, binding.turn_id, prefix.events[-1].event_sequence))
    _require(cur.fetchone() is None,
        "Settled model checkpoint has an uncheckpointed graph event tail")
    materials = read_unapproved_tool_materials(original, binding, native.snapshot.values.get("messages", []),
        jobs, event_log=events, projected_outputs=outputs)
    return call, prefix, events, tuple(materials), outputs, artifacts_hash, objects_hash, request_upload


async def read_settled_model_pending(tasks, binding, task_id, *, native_reader):
    """Project the shared strict reader; never admit, send, execute or write."""
    read = await read_pending_message(tasks, binding, task_id, native_reader=native_reader)
    _require(isinstance(read, FrameworkMessagePendingRead),
        "Settled model reader does not accept a paused subagent checkpoint")
    _require(read.completed_model_call is not None, "Pending checkpoint has no selected settled model response")
    return FrameworkSettledModelPendingRead(read.graph_input_asset, read.source, read.native_read,
        read.completed_model_call, read.completed_model_response, read.checkpoint_event_prefix, read.event_log)


async def _read_settled_model_response(tasks, binding, call, native):
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.application.models.framework_model_evidence import FrameworkModelEvidence
    from src.application.models.framework_model_call_policy import (
        canonical_model_input, decode_completed_graph_response,
    )

    objects = ArtifactStorageService(tasks._settings)
    try:
        if call.phase == "ready" and call.request is None:
            return None
        evidence = FrameworkModelEvidence(objects=objects)
        request = await evidence.read(call.request)
        _require(hashlib.sha256(canonical_model_input(request)).hexdigest() == call.intent.request_sha256
            and isinstance(request, dict)
            and request.get("configuration_fingerprint") == call.intent.model_config_fingerprint
            and isinstance(request.get("messages"), list)
            and isinstance(request.get("tools"), list) and isinstance(request.get("options"), dict),
            "Settled model request differs from its original configuration or request digest")
        request_messages = messages_from_dict(request["messages"])
        native_messages = native.snapshot.values.get("messages", [])
        if call.intent.purpose != "summary":
            _require(native_messages and len(request_messages) >= len(native_messages)
                and request_messages[-len(native_messages):] == native_messages,
                "Settled model request messages differ from the exact pending checkpoint")
        if call.phase == "ready":
            return None
        selected = next(item for item in call.response_observations
            if item.observation_id == call.settled_response_id)
        payload = await evidence.read_response(binding, call.intent, selected.response)
        return decode_completed_graph_response(payload, call.usage)
    finally:
        await objects.close()


@dataclass(frozen=True)
class FrameworkMessagePendingRead:
    graph_input_asset: FrameworkPreparedGraphInputAsset
    source: RuntimeCheckpointSource
    native_read: NativePendingRead
    checkpoint_event_prefix: RuntimeCheckpointEventPrefix
    event_log: list[dict]
    event_references: tuple[RuntimeEventReference, ...]
    tool_jobs: tuple[ToolJobRecord, ...]
    tool_materials: tuple
    projected_outputs: dict = field(repr=False)
    model_calls_sha256: str
    tool_jobs_sha256: str
    tool_artifacts_sha256: str
    tool_external_objects_sha256: str
    originals: tuple = field(repr=False)
    completed_model_call: FrameworkModelCallRecord | None = None
    ready_model_call: FrameworkModelCallRecord | None = None
    ready_request_upload: FrameworkModelEvidenceUpload | None = None
    completed_model_response: ModelResponse | None = field(default=None, repr=False)
    execution_authority: Literal[False] = False


def require_pending_tool_originals(original, binding, native, jobs, *, event_log, projected_outputs):
    """Verify a settled root tools batch, including already saved sibling writes.

    This deliberately supplies no general model/child/error/interrupt recovery
    rule. Those facts remain visible in native_pending and need reconciliation.
    """
    snapshot = native.snapshot
    tasks = {task.id: task for task in snapshot.tasks}
    _require(snapshot.next == ("tools",) and tasks and len(tasks) == len(snapshot.tasks)
        and not snapshot.interrupts and all(task.name == "tools" and task.error is None
            and not task.interrupts and task.state is None for task in tasks.values()),
        "Ordinary pending originals require an unresolved-error-free root tools batch")
    messages = snapshot.values.get("messages", [])
    source = next((message for message in reversed(messages) if isinstance(message, AIMessage)), None)
    _require(source is not None and source.id and not source.invalid_tool_calls
        and len(source.tool_calls) == len(tasks)
        and len({call.get("id") for call in source.tool_calls}) == len(tasks),
        "Ordinary pending tools have no unambiguous original source batch")
    by_task = {}
    represented = {}
    for message in messages:
        if isinstance(message, ToolMessage) and isinstance(message.artifact, dict) and TOOL_PROJECTION_KEY in message.artifact:
            material = parse_tool_projection(message.artifact[TOOL_PROJECTION_KEY])
            if material.binding_fingerprint == binding.fingerprint:
                represented[material.record.job_id] = message
    for job in jobs:
        _require(CHILD_EXECUTION_KEY not in job.metadata,
            "Ordinary root pending ToolJob cannot carry a nested execution identity")
        _require(job.metadata.get("framework_binding_id") == binding.binding_id
            and (job.session_id, job.turn_id) == (binding.session_id, binding.turn_id)
            and job.status.value in SETTLED_TOOL_STATUSES and job.completed_at is not None,
            "Ordinary pending ToolJob has an unknown or unsettled original effect")
        try:
            position = FrameworkNativeToolTask.model_validate(job.metadata.get(NATIVE_TASK_KEY))
        except ValidationError as exc:
            raise FrameworkMessageStageRecoveryRequired("Ordinary pending ToolJob has no supported pre-effect native identity") from exc
        _require(position.binding_fingerprint == binding.fingerprint and position.thread_id == binding.thread_id
            and position.checkpoint_namespace == "" and position.tool_name == job.tool_key
            and framework_tool_call_id(binding, position) == job.call_id
            and approval_value_hash(position.arguments) == approval_value_hash(job.input_payload),
            "Ordinary pending ToolJob differs from its original native call")
        if position.graph_task_id not in tasks:
            _require(job.id in represented, "Ordinary pending has an unrelated unprojected ToolJob")
            continue
        calls = [call for call in source.tool_calls if call.get("id") == position.tool_call_id]
        _require(position.graph_task_id not in by_task and position.source_message_id == source.id
            and len(calls) == 1 and calls[0].get("name") == position.tool_name
            and approval_value_hash(calls[0].get("args")) == approval_value_hash(position.arguments),
            "Ordinary pending task has no exact original business call")
        task = tasks[position.graph_task_id]
        if task.result is not None:
            _require(isinstance(task.result, dict) and set(task.result) == {"messages"}
                and job.id in represented and task.result["messages"] == [represented[job.id]],
                "Ordinary pending saved sibling result differs from its original tool message")
        else:
            _require(job.id not in represented, "Ordinary pending unfinished task already has a projected result")
        by_task[position.graph_task_id] = job
    _require(set(by_task) == set(tasks), "Ordinary pending has a task without its original settled ToolJob")
    return tuple(read_unapproved_tool_materials(original, binding, messages,
        [job for job in jobs if job.id in represented], event_log=event_log, projected_outputs=projected_outputs))


def _read_originals(tasks, binding, task_id, before, native, *, allow_recovery_predecessor=False,
                    verify_external_objects=False):
    with postgres_connect(tasks._settings) as connection, connection.cursor() as cur:
        configure_runtime_owner_transaction(cur, tasks._settings)
        return _assemble_originals(cur, tasks, binding, task_id, before, native,
            allow_recovery_predecessor=allow_recovery_predecessor,
            verify_external_objects=verify_external_objects)


def _pending_originals(tasks, binding, task_id, *, allow_recovery_predecessor=False):
    with postgres_connect(tasks._settings) as connection, connection.cursor() as cur:
        configure_runtime_owner_transaction(cur, tasks._settings)
        return read_message_originals(cur, tasks, binding, task_id, allow_unsealed=True,
            allow_recovery_predecessor=allow_recovery_predecessor)


def _assemble_originals(cur, tasks, binding, task_id, before, native, *, allow_recovery_predecessor=False,
                        verify_external_objects=False):
    if native.snapshot.next == ("model",):
        call, prefix, events, materials, outputs, artifacts_hash, objects_hash, request_upload = _assemble_settled_model_originals(
            cur, tasks, binding, task_id, before, native,
            allow_recovery_predecessor=allow_recovery_predecessor)
        original, source, _, jobs, model_hash, tool_hash = before[:6]
        return FrameworkMessagePendingRead(original, source, native, prefix, events, tuple(prefix.events), tuple(jobs),
            materials, outputs, model_hash, tool_hash, artifacts_hash, objects_hash, before,
            completed_model_call=call if call is not None and call.phase == "completed" else None,
            ready_model_call=call if call is not None and call.phase == "ready" else None, ready_request_upload=request_upload)
    current = read_message_originals(cur, tasks, binding, task_id, allow_unsealed=True,
        allow_recovery_predecessor=allow_recovery_predecessor)
    _require(current == before, "Ordinary pending original materials changed during native read")
    original, source, completion, jobs, model_hash, tool_hash, _, _, budget = current
    checked_native = read_native_pending_original(cur, tasks._settings, source, native.proof, original)
    _require(checked_native == native, "Ordinary pending native originals changed after native I/O")
    _require(completion is None and all(call.phase == "completed" for call in budget.calls),
        "Ordinary pending model attempts are unresolved or already completed as a graph")
    prefix_events = read_checkpoint_event_prefix(cur, tasks._settings, source, original, native)
    prefix = RuntimeCheckpointEventPrefix.model_validate(native.checkpoint_event_prefix)
    _require(prefix.schema_version in {2, 3}
        and read_model_budget_material(binding, prefix.root_model_budget_material) == budget,
        "Ordinary pending checkpoint model settlement differs from its original ledger")
    outputs, artifacts_hash, external_objects_hash = read_projected_job_outputs(cur, tasks._settings, jobs,
        include_artifact_digest=True, verify_external_objects=verify_external_objects)
    tail_events, tail_references = read_pending_tool_event_tail(cur, tasks._settings, binding,
        prefix, native, jobs, prefix_event_log=prefix_events)
    events = [*prefix_events, *tail_events]
    materials = require_pending_tool_originals(original, binding, native, jobs,
        event_log=events, projected_outputs=outputs)
    references = (*prefix.events, *tail_references)
    return FrameworkMessagePendingRead(original, source, native, prefix, events, references, tuple(jobs),
        materials, outputs, model_hash, tool_hash, artifacts_hash, external_objects_hash, current)


def read_pending_message_in_transaction(cur, tasks, binding, task_id, proof, *, allow_recovery_predecessor=False,
                                        verify_external_objects=True):
    """Revalidate the exact pending source while caller locks are held."""
    from src.application.runtime.framework_native_schema import native_schema_read_scope

    before = read_message_originals(cur, tasks, binding, task_id, allow_unsealed=True,
        allow_recovery_predecessor=allow_recovery_predecessor)
    original, source = before[:2]
    with native_schema_read_scope(cur):
        native = read_native_pending_original(cur, tasks._settings, source, proof, original)
        if _is_paused_subagent_root(native):
            from src.application.deep_agents.native_pending import collect_native_subagent_pending_in_transaction

            child = collect_native_subagent_pending_in_transaction(cur, tasks._settings, source, proof, original)
            return _assemble_paused_subagent_originals(cur, tasks, binding, task_id, before, native, child,
                allow_recovery_predecessor=allow_recovery_predecessor)
    return _assemble_originals(cur, tasks, binding, task_id, before, native,
        allow_recovery_predecessor=allow_recovery_predecessor,
        verify_external_objects=verify_external_objects)


def _pending_recovery_sha256(read, *, schema_version, include_artifact_digest, include_external_objects=False):
    value = {
        "schema_version": schema_version,
        "scope": "settled_ordinary_graph_pending",
        "binding": read.source.binding.model_dump(mode="json"),
        "source": read.source.model_dump(mode="json"),
        "graph_input_sha256": read.graph_input_asset.asset_sha256,
        "native_pending": read.native_read.proof.model_dump(mode="json"),
        "checkpoint_event_prefix": read.checkpoint_event_prefix.model_dump(mode="json"),
        "event_references": [item.model_dump(mode="json") for item in read.event_references],
        "event_log_sha256": approval_value_hash(read.event_log),
        "model_calls_sha256": read.model_calls_sha256,
        "tool_jobs_sha256": read.tool_jobs_sha256,
    }
    if include_artifact_digest:
        value["tool_artifacts_sha256"] = read.tool_artifacts_sha256
    if include_external_objects:
        value["tool_external_objects_sha256"] = read.tool_external_objects_sha256
    return approval_value_hash(value)


CURRENT_PENDING_RECOVERY_DIGEST_VERSION = 3


def pending_recovery_digest_version(read):
    if isinstance(read, FrameworkPausedSubagentOriginalRead):
        return 8
    if read.ready_model_call is not None:
        return 6 if read.ready_model_call.request is None else 5
    if read.completed_model_call is not None:
        return 4
    if read.native_read.proof.next_nodes == ("model",):
        return 7
    return CURRENT_PENDING_RECOVERY_DIGEST_VERSION


def pending_recovery_sha256(read, *, version):
    """Digest each pending-material contract under its explicit format version."""
    if type(version) is not int or version not in {1, 2, 3, 4, 5, 6, 7, 8}:
        raise ValueError("Unsupported ordinary pending digest version")
    if version == 8:
        if (not isinstance(read, FrameworkPausedSubagentOriginalRead)
            or pending_recovery_digest_version(read) != 8 or read.source is None
            or read.execution_authority is not False):
            raise ValueError("Paused subagent digest requires exact non-authoritative original materials")
        return _paused_subagent_original_sha256(read)
    if version == 7:
        if pending_recovery_digest_version(read) != 7:
            raise ValueError("Unreserved model digest requires an exact model checkpoint without a reservation")
        return _pending_recovery_sha256(read, schema_version=7,
            include_artifact_digest=True, include_external_objects=True)
    if version in {5, 6}:
        if pending_recovery_digest_version(read) != version or read.completed_model_call is not None:
            raise ValueError("Unsent model pending digest requires one exact ready reservation")
        return approval_value_hash({"schema_version": version,
            "originals_sha256": _pending_recovery_sha256(read, schema_version=3,
                include_artifact_digest=True, include_external_objects=True),
            "ready_model_call": read.ready_model_call.model_dump(mode="json")})
    if version == 4:
        if read.completed_model_call is None:
            raise ValueError("Model pending digest requires an exact selected completed response")
        return approval_value_hash({"schema_version": 4,
            "originals_sha256": _pending_recovery_sha256(read, schema_version=3,
                include_artifact_digest=True, include_external_objects=True),
            "completed_model_call": read.completed_model_call.model_dump(mode="json")})
    return _pending_recovery_sha256(read, schema_version=version, include_artifact_digest=version >= 2,
        include_external_objects=version >= 3)


def _legacy_stage46_artifact_digest(read):
    """Exact §1076 Stage46 wire form, which added artifacts before versioning the digest."""
    return _pending_recovery_sha256(read, schema_version=1, include_artifact_digest=True)


def require_child_pause_admissions(read, stage):
    """Recompute every prior v8 digest at its own immutable ACK boundary.

    No upstream counterpart (checked: inherited checkpoint prefix, v4 §10.1):
    the SDK did not advance. Only the application pause projection can grow.
    The event reader has already authenticated each writer against its claim.
    """
    from src.application.runtime.turn_projection import acknowledged_child_pause_events

    count = acknowledged_child_pause_events(read.event_log)
    size = len(read.event_references)
    _require(size == len(read.event_log) and pending_recovery_sha256(read, version=8) == read.original_sha256,
        "Current child pause materials differ from their original digest")
    for link in stage.recoveries:
        if link.pending_sha256_version != 8:
            continue
        boundary = len(link.native_event_references)
        _require(size - count <= boundary <= size, "Child pause admission lost its original callback boundary")
        original = replace(read, event_log=read.event_log[:boundary], event_references=read.event_references[:boundary],
            original_sha256=link.pending_sha256)
        _require(pending_recovery_sha256_matches(original, link, stage_schema_version=stage.schema_version),
            "Child pause projection changed previously admitted originals")


def pending_recovery_sha256_matches(read, link, *, stage_schema_version):
    """Verify Stage48 object proofs and the explicit or legacy prior contracts."""
    if link.pending_sha256_version == 8:
        paused_proof = isinstance(read, FrameworkPausedSubagentOriginalRead)
        if (stage_schema_version < 61 or not paused_proof or read.source is None
            or (stage_schema_version < 64 and read.has_pause_projection)
            or read.source != link.pending_source or read.execution_authority is not False
            or read.root_native_read.proof.model_dump(mode="json") != link.native_pending_proof
            or [item.model_dump(mode="json") for item in read.event_references] != link.native_event_references):
            return False
        return pending_recovery_sha256(read, version=8) == read.original_sha256 == link.pending_sha256
    if link.pending_sha256_version == 7:
        if stage_schema_version < 56 or read.source != link.pending_source:
            return False
        call = read.ready_model_call or read.completed_model_call
        if call is not None:
            # The shared reader authenticated this reservation's producer.
            # Prior admission must still match every pre-reservation fact.
            if call.owner_task_id != link.task_id or call.reservation_transfers:
                return False
            from src.application.models.framework_model_budget_projection import model_call_records_sha256

            budget = read.originals[-1]
            original_budget = budget.model_copy(update={"calls": [item for item in budget.calls if item != call]})
            read = replace(read, ready_model_call=None, completed_model_call=None,
                model_calls_sha256=model_call_records_sha256(original_budget))
        return (pending_recovery_digest_version(read) == 7
            and pending_recovery_sha256(read, version=7) == link.pending_sha256)
    if link.pending_sha256_version in {5, 6}:
        version = link.pending_sha256_version
        call = read.ready_model_call or read.completed_model_call
        if stage_schema_version < 49 + version or call is None or read.source != link.pending_source:
            return False
        transfers = call.reservation_transfers
        settled = read.completed_model_call is not None
        if settled and (not transfers or call.owner_task_id != link.task_id):
            return False
        attachment_transfer = None
        if (call.request is None) != (version == 6):
            # The upload journal identifies which transfer owner bound the
            # request. Only prefixes before that attachment can match v6.
            upload = read.ready_request_upload
            if version != 6 or call.request is None or upload is None:
                return False
            attachment_transfer = next((index for index, transfer in enumerate(transfers)
                if transfer.successor == upload.origin), None)
            if attachment_transfer is None:
                return False
        from src.application.models.framework_model_budget_projection import model_call_records_sha256
        from src.schemas.framework_model_call import FrameworkModelBudgetSnapshot

        budget = read.originals[-1]
        matches = 0
        for count in range(len(transfers) + (0 if settled else 1)):
            if attachment_transfer is not None and count > attachment_transfer:
                break
            kept_transfers = transfers[:count]
            target_owner = kept_transfers[-1].successor if kept_transfers else (
                transfers[0].predecessor if transfers else None)
            base = call if target_owner is None else call.model_copy(update={"schema_version": 2 if count else 1,
                "owner_task_id": target_owner.owner_task_id,
                "owner_attempt_id": target_owner.owner_attempt_id,
                "owner_epoch": target_owner.owner_epoch,
                "observer_token_sha256": target_owner.observer_token_sha256,
                "reservation_transfers": kept_transfers})
            if attachment_transfer is not None:
                base = base.model_copy(update={"request": None})
            if settled:
                # Only the ready record authenticated by the actual transfer
                # may match the old admission. Keep the completion intact.
                base = base.model_copy(update={"phase": "ready", "started_at": None,
                    "settled_at": None, "settled_response_id": None, "usage": None,
                    "outcome_code": None, "response_observations": [], "wire_observations": []})
            if count < len(transfers):
                encoded = json.dumps(base.model_dump(mode="json"), sort_keys=True,
                    ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                if hashlib.sha256(encoded.encode("utf-8")).hexdigest() != transfers[count].predecessor_record_sha256:
                    continue
            base_budget = FrameworkModelBudgetSnapshot(policy=budget.policy, calls=[
                base if item.intent.attempt_id == base.intent.attempt_id else item for item in budget.calls])
            frozen = replace(read, ready_model_call=base, completed_model_call=None,
                model_calls_sha256=model_call_records_sha256(base_budget))
            if pending_recovery_sha256(frozen, version=version) == link.pending_sha256:
                matches += 1
        return matches == 1
    if getattr(read, "ready_model_call", None) is not None:
        return False
    if link.pending_sha256_version == 4:
        return (stage_schema_version >= 52 and read.completed_model_call is not None
            and read.source == link.pending_source
            and pending_recovery_sha256(read, version=4) == link.pending_sha256)
    if (getattr(read, "completed_model_call", None) is not None
        or getattr(read.native_read.proof, "next_nodes", None) == ("model",)):
        return False
    selected_source = getattr(link, "pending_source", None)
    if selected_source is not None and (stage_schema_version < 53 or read.source != selected_source):
        return False
    if stage_schema_version >= 48:
        return (link.pending_sha256_version == CURRENT_PENDING_RECOVERY_DIGEST_VERSION
            and pending_recovery_sha256(read, version=CURRENT_PENDING_RECOVERY_DIGEST_VERSION) == link.pending_sha256)
    if stage_schema_version == 47:
        return (link.pending_sha256_version == 2
            and pending_recovery_sha256(read, version=2) == link.pending_sha256)
    # Stage46 was committed with the original v1 digest and with the §1076
    # artifact digest mislabeled as schema_version=1. Preserve those wire forms.
    return (stage_schema_version == 46 and link.pending_sha256_version is None
        and link.pending_sha256 in {pending_recovery_sha256(read, version=1),
            _legacy_stage46_artifact_digest(read)})


async def read_pending_message(tasks, binding, task_id, *, native_reader, allow_recovery_predecessor=False,
                               verify_external_objects=True):
    """Stable read evidence only; admission must recheck the head under its locks."""
    try:
        before = await asyncio.to_thread(_pending_originals, tasks, binding, task_id,
            allow_recovery_predecessor=allow_recovery_predecessor)
        original, source = before[:2]
        native = await _collect_pending_native(original, source, binding, native_reader)
        prefix = RuntimeCheckpointEventPrefix.model_validate(native.checkpoint_event_prefix)
        if prefix.task_id != source.task_id:
            # Tools and model checkpoints share the same exact producer rule;
            # the durable task/stage lineage must authenticate this identity.
            task_id = prefix.task_id
            before = await asyncio.to_thread(_pending_originals, tasks, binding, task_id,
                allow_recovery_predecessor=allow_recovery_predecessor)
            original, source = before[:2]
            native = await _collect_pending_native(original, source, binding, native_reader)
        if _is_paused_subagent_root(native):
            child_pending = await _collect_pending_paused_subagent(
                original, source, binding, native, native_reader)
            return await asyncio.to_thread(_read_paused_subagent_originals, tasks, binding,
                task_id, before, native, child_pending,
                allow_recovery_predecessor=allow_recovery_predecessor)
        # Match the completed-message reader's boundary: disposing native I/O
        # can yield too. Recheck application originals only after that boundary.
        assembled = await asyncio.to_thread(_read_originals, tasks, binding, task_id, before, native,
            allow_recovery_predecessor=allow_recovery_predecessor,
            verify_external_objects=verify_external_objects)
        selected_call = assembled.completed_model_call or assembled.ready_model_call
        if selected_call is not None:
            response = await _read_settled_model_response(tasks, binding, selected_call, native)
            checked = await asyncio.to_thread(_read_originals, tasks, binding, task_id, before, native,
                allow_recovery_predecessor=allow_recovery_predecessor,
                verify_external_objects=verify_external_objects)
            _require(checked == assembled, "Settled model originals changed after object reads")
            assembled = replace(assembled, completed_model_response=response)
    except Exception as exc:
        logger.warning("framework_message_pending_originals_rejected", extra={"binding_id": binding.binding_id,
            "task_id": task_id, "error_type": type(exc).__name__})
        if isinstance(exc, (ValueError, TypeError)):
            raise FrameworkMessageStageRecoveryRequired("Ordinary pending originals are missing or unsupported") from exc
        raise
    logger.info("framework_message_pending_originals_read", extra={"binding_id": binding.binding_id,
        "task_id": task_id, "checkpoint_id": native.proof.checkpoint_id,
        "tool_jobs": len(assembled.tool_jobs), "saved_sibling_materials": len(assembled.tool_materials)})
    return assembled


def _read_paused_subagent_model_originals(cur, tasks, binding, paused, budget, evidence):
    """Authenticate every selected object against the same transaction's native history."""

    children = {item.checkpoint_namespace: item for item in (*paused.completed_children, paused.child_pending)}
    calls = []
    for call in budget.calls:
        namespace = call.intent.checkpoint_namespace or ""
        if call.intent.purpose != "subagent" and namespace.partition("|")[0] not in children:
            continue
        parent, separator, task_id = namespace.rpartition("|model:")
        _require(call.intent.purpose == "subagent" and separator and parent in children and task_id,
            "Paused child model evidence has no collected native checkpoint position")
        calls.append((call, children[parent], task_id))
    responses = []
    try:
        for call, child, model_task_id in calls:
            namespace = call.intent.checkpoint_namespace
            selected = require_settled_pending_subagent_model_call(binding, paused.source, child, budget,
                model_task_id=model_task_id, branch_name=child.subagent_type, checkpoint_namespace=namespace)
            _, messages = _read_child_response(evidence, binding, selected)
            _require(selected == call, "Child model selection differs from the paused ledger")
            responses.append((call, child.checkpoint_namespace, model_task_id, messages))
    except (ValueError, RuntimeError) as exc:
        logger.warning("framework_paused_child_model_evidence_rejected", extra={
            "binding_id": binding.binding_id, "task_id": paused.source.task_id,
            "error_type": type(exc).__name__})
        raise FrameworkMessageStageRecoveryRequired(
            "Paused child model original evidence is unavailable or changed") from exc
    # The final object read can outlive an earlier checkpoint observation.
    # Resolve the entire native sequence only after all object I/O has ended.
    histories = {ns: _read_child_model_history(cur, tasks._settings, binding, child, budget)
        for ns, child in children.items()}
    verified = []
    for call, child_namespace, model_task_id, messages in responses:
        _require(histories[child_namespace].get(model_task_id) == messages,
            "Settled child response differs from its exact original model writes")
        verified.append({"model_attempt_id": call.intent.attempt_id,
            "model_call_sha256": approval_value_hash(call.model_dump(mode="json")),
            "checkpoint_namespace": call.intent.checkpoint_namespace, "model_task_id": model_task_id,
            "native_message_sha256": approval_value_hash(messages_to_dict(messages))})
    logger.info("framework_paused_child_model_originals_read", extra={
        "binding_id": binding.binding_id, "task_id": paused.source.task_id,
        "model_original_count": len(verified)})
    return verified


def _is_paused_subagent_root(native):
    from langchain_core.messages import AIMessage

    snapshot = native.snapshot
    if (snapshot.next != ("tools",) or len(snapshot.tasks) != 1
        or snapshot.tasks[0].name != "tools" or snapshot.tasks[0].error is not None
        or not snapshot.tasks[0].interrupts):
        return False
    source = next((message for message in reversed(snapshot.values.get("messages", []))
        if isinstance(message, AIMessage)), None)
    return bool(source is not None and not source.invalid_tool_calls
        and len(source.tool_calls) == 1 and source.tool_calls[0].get("name") == "task")


async def _collect_pending_paused_subagent(original, source, binding, expected_root, native_reader):
    from src.application.deep_agents.native_pending import collect_native_pending, collect_native_subagent_pending

    async with native_reader(original, source=source) as (graph, saver):
        config = {"configurable": {"thread_id": binding.thread_id,
            "checkpoint_id": expected_root.proof.checkpoint_id}}
        root = await collect_native_pending(graph, saver, config)
        _require(root == expected_root,
            "Paused subagent root checkpoint changed before dynamic child inspection")
        child = await collect_native_subagent_pending(graph, saver, config, root)
        _require(await collect_native_pending(graph, saver, root.snapshot.config) == root,
            "Paused subagent root checkpoint changed during dynamic child inspection")
        return child


def _read_paused_subagent_originals(tasks, binding, task_id, before, native, child_pending, *,
                                    allow_recovery_predecessor=False):
    from src.application.runtime.framework_native_schema import native_schema_read_scope

    with postgres_connect(tasks._settings) as connection, connection.cursor() as cur, native_schema_read_scope(cur):
        configure_runtime_owner_transaction(cur, tasks._settings)
        return _assemble_paused_subagent_originals(cur, tasks, binding, task_id, before, native, child_pending,
            allow_recovery_predecessor=allow_recovery_predecessor)


def _assemble_paused_subagent_originals(cur, tasks, binding, task_id, before, native, child_pending, *,
                                         allow_recovery_predecessor=False):
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.application.models.framework_model_evidence import FrameworkModelEvidence

    def domain():
        return _assemble_paused_subagent_domain(cur, tasks, binding, task_id, before, native, child_pending,
            allow_recovery_predecessor=allow_recovery_predecessor)

    paused = domain()
    objects = ArtifactStorageService(tasks._settings)
    try:
        evidence = FrameworkModelEvidence(objects=objects)
        verified = _read_paused_subagent_model_originals(cur, tasks, binding, paused, before[-1], evidence)
        checked = domain()
        _require(checked == paused, "Paused subagent originals changed after reading child model objects")
        _require(_read_paused_subagent_model_originals(cur, tasks, binding, checked, before[-1], evidence) == verified,
            "Paused child model originals changed before digest sealing")
    finally:
        objects.close_sync()
    _require(read_message_originals(cur, tasks, binding, task_id, allow_unsealed=True,
        allow_recovery_predecessor=allow_recovery_predecessor) == before,
        "Paused model ledger or source changed during final object read")
    current = read_paused_subagent_pending_original(cur, tasks, checked.source, native, child_pending, before[0])
    expected = replace(checked, domain_originals=None)
    _require(current == replace(expected, original_sha256=_paused_subagent_original_sha256(expected)),
        "Paused native checkpoint or callbacks changed during final object read")
    originals = {**checked.domain_originals, "child_model_originals": verified}
    if FRAMEWORK_SUBAGENT_PAUSE_KEY in before[0].feature_flags:
        originals["native_pause_result"] = _project_native_child_pause(checked, before[0], before[-1])
    result = replace(checked, domain_originals=originals)
    return replace(result, original_sha256=_paused_subagent_original_sha256(result))


def _project_native_child_pause(read, original, budget):
    """Reconstruct the adapter return, never a Command or an execution grant."""
    from src.application.deep_agents.native_pause import subagent_pause_position
    from src.application.deep_agents.result_projection import project_deep_agent_result
    from src.application.models.framework_model_budget_projection import capture_model_budget_material
    from src.application.runtime.turn_projection import project_deep_agent_checkpoint_callback_facts

    binding = read.source.binding
    root = read.root_native_read
    pause = subagent_pause_position(binding, root, read.child_pending)
    _require(pause.matches_subagent_topology(original, original.required_message_stage_version),
        "Paused child has no matching original pause topology")
    facts = project_deep_agent_checkpoint_callback_facts(original.runtime_preparation,
        event_log=read.event_log, returned_event_offset=read.checkpoint_event_prefix.returned_event_offset)
    result = project_deep_agent_result(
        {**root.snapshot.values, "__interrupt__": root.snapshot.tasks[0].interrupts},
        stage=facts.adapter_stage, subagent_events=facts.subagent_events,
        native_pause=pause.model_dump(mode="json"), root_model_budget=capture_model_budget_material(binding, budget),
        structured_output_version=original.feature_flags.get("structured_output_version"),
        summary_coverage_version=original.feature_flags.get("summary_coverage_version"))
    logger.info("framework_native_child_pause_result_reconstructed", extra={
        "binding_id": binding.binding_id, "task_id": read.source.task_id, "boundary": pause.boundary,
        "checkpoint_id": pause.checkpoint_id, "child_checkpoint_id": pause.subagent.checkpoint_id})
    return asdict(result)


def _assemble_paused_subagent_domain(cur, tasks, binding, task_id, before, native, child_pending, *,
                                      allow_recovery_predecessor=False):
    current = read_message_originals(cur, tasks, binding, task_id, allow_unsealed=True,
        allow_recovery_predecessor=allow_recovery_predecessor)
    _require(current == before, "Paused subagent original message materials changed during native read")
    original, source, completion, jobs, model_hash, tool_hash, stage_hash, applied, budget = current
    paused = read_paused_subagent_pending_original(
        cur, tasks, source, native, child_pending, original)
    _require(completion is None and all(call.phase == "completed" for call in budget.calls),
        "Paused subagent has unresolved model attempts or an existing graph completion")
    prefix = paused.checkpoint_event_prefix
    _require(prefix.schema_version in {2, 3},
        "Paused subagent checkpoint has no original model budget")
    prefix_budget = read_model_budget_material(binding, prefix.root_model_budget_material)
    prefix_calls = {call.intent.attempt_id: call for call in prefix_budget.calls}
    current_calls = {call.intent.attempt_id: call for call in budget.calls}
    _require(prefix_budget.policy == budget.policy
        and len(prefix_calls) == len(prefix_budget.calls)
        and len(current_calls) == len(budget.calls)
        and all(current_calls.get(key) == value for key, value in prefix_calls.items()),
        "Paused subagent checkpoint model settlement differs from its original ledger")
    for key, call in current_calls.items():
        if key in prefix_calls:
            continue
        namespace = call.intent.checkpoint_namespace or ""
        _require("|model:" in namespace,
            "Paused subagent added model call has no exact child native position")
        selected = require_settled_pending_subagent_model_call(
            binding, source, paused.child_pending, budget,
            model_task_id=namespace.rsplit("|model:", 1)[-1],
            branch_name=paused.child_pending.subagent_type, checkpoint_namespace=namespace)
        _require(selected == call,
            "Paused subagent added model call differs from its native position")
    _require(all(job.status.value in SETTLED_TOOL_STATUSES and job.completed_at is not None for job in jobs),
        "Paused subagent still has an unsettled tool effect")
    outputs, artifacts_hash, objects_hash = read_projected_job_outputs(
        cur, tasks._settings, jobs, include_artifact_digest=True, verify_external_objects=True)
    # Parent and dynamic child share one application ordinal sequence.
    # Verify their union once, rather than independently demanding that
    # each graph account for every ToolJob in the turn.
    messages = [*native.snapshot.values.get("messages", []),
        *(message for child in paused.completed_children for message in child.snapshot.values["messages"]),
        *paused.child_pending.snapshot.values.get("messages", [])]
    materials = read_unapproved_tool_materials(original, binding, messages, jobs,
        event_log=paused.event_log, projected_outputs=outputs, applied_materials=applied)
    after = read_message_originals(cur, tasks, binding, task_id, allow_unsealed=True,
        allow_recovery_predecessor=allow_recovery_predecessor)
    _require(after == current,
        "Paused subagent domain originals changed while verifying external effects")
    _require(read_paused_subagent_pending_original(
        cur, tasks, source, native, child_pending, original) == paused,
        "Paused subagent native or event originals changed while verifying external effects")
    domain = {
        "graph_input_sha256": original.asset_sha256,
        "stage_source_sha256": stage_hash,
        "model_calls_sha256": model_hash,
        "model_budget": budget.model_dump(mode="json"),
        "tool_jobs_sha256": tool_hash,
        "tool_jobs": [job.model_dump(mode="json") for job in jobs],
        "tool_materials": [item.model_dump(mode="json") for item in materials],
        "projected_outputs": deepcopy(outputs),
        "tool_artifacts_sha256": artifacts_hash,
        "tool_external_objects_sha256": objects_hash,
    }
    if paused.completed_children:
        domain["completed_subagents"] = [child.proof() for child in paused.completed_children]
    checked = replace(paused, domain_originals=deepcopy(domain))
    logger.info("framework_paused_subagent_domain_originals_read", extra={
        "binding_id": binding.binding_id, "task_id": task_id, "model_call_count": len(budget.calls),
        "tool_job_count": len(jobs), "tool_material_count": len(materials)})
    return replace(checked, original_sha256=_paused_subagent_original_sha256(checked))


async def _collect_pending_native(original, source, binding, native_reader):
    async with native_reader(original, source=source) as (graph, saver):
        config = {"configurable": {"thread_id": binding.thread_id}}
        native = await collect_native_pending(graph, saver, config)
        _require(await collect_native_pending(graph, saver, native.snapshot.config) == native,
            "Ordinary pending native head or writes changed during original read")
        return native
