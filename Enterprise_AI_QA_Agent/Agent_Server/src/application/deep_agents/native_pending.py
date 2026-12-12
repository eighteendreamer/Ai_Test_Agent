"""Read pending native facts; never admit or execute a continuation.

No upstream counterpart (checked: native_terminal, native_approval_batch,
LangGraph 1.2.12 StateSnapshot, v4 §10.1): ordinary nonterminal recovery needs
the exact tasks and pending writes as well as channel values. Business effects,
model settlement and current-owner admission remain separate obligations.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
import logging
from typing import Literal

from langgraph.channels import UntrackedValue
from langgraph.constants import CONFIG_KEY_CHECKPOINTER
from langgraph.types import StateSnapshot
from pydantic import BaseModel, ConfigDict, Field

from src.application.deep_agents.native_terminal import _native_hash, _require
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired


logger = logging.getLogger(__name__)


class NativePendingProof(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    scope: Literal["native_graph_pending_only"] = "native_graph_pending_only"
    execution_authority: Literal[False] = False
    binding_fingerprint: str
    thread_id: str
    checkpoint_namespace: Literal[""] = ""
    checkpoint_id: str = Field(min_length=1)
    checkpoint_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    pending_writes_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    next_nodes: tuple[str, ...]
    task_count: int = Field(ge=1)
    pending_write_count: int = Field(ge=0)
    serializer: str
    uncheckpointed_channels: tuple[str, ...] = ()


@dataclass(frozen=True)
class NativeSubagentPendingRead:
    root_checkpoint_id: str
    root_task_id: str
    checkpoint_namespace: str
    subagent_type: str
    checkpoint_id: str
    checkpoint_sha256: str
    snapshot_sha256: str
    pending_writes_sha256: str
    snapshot: StateSnapshot
    execution_authority: Literal[False] = False


@dataclass(frozen=True)
class NativeCompletedSubagentRead:
    checkpoint_namespace: str
    subagent_type: str
    checkpoint_id: str
    tool_call_id: str
    root_write_checkpoint_id: str
    checkpoint_sha256: str
    pending_writes_sha256: str
    snapshot: StateSnapshot
    execution_authority: Literal[False] = False

    def proof(self):
        from src.application.deep_agents.checkpoint_provider import checkpoint_serializer

        return {"checkpoint_namespace": self.checkpoint_namespace, "subagent_type": self.subagent_type,
            "checkpoint_id": self.checkpoint_id, "tool_call_id": self.tool_call_id,
            "root_write_checkpoint_id": self.root_write_checkpoint_id,
            "checkpoint_sha256": self.checkpoint_sha256, "pending_writes_sha256": self.pending_writes_sha256,
            "snapshot_sha256": _native_hash(checkpoint_serializer(), _snapshot_material(self.snapshot)),
            "execution_authority": self.execution_authority}


@dataclass(frozen=True)
class NativePendingRead:
    proof: NativePendingProof
    snapshot: StateSnapshot
    checkpoint_timestamp: str | None = None
    checkpoint_event_prefix: dict | None = None


def _snapshot_material(snapshot):
    """Keep every official snapshot/task field, including nested task states."""
    material = dict(snapshot._asdict())
    tasks = []
    for task in snapshot.tasks:
        value = dict(task._asdict())
        if isinstance(task.state, StateSnapshot):
            value["state"] = _snapshot_material(task.state)
        tasks.append(value)
    material["tasks"] = tasks
    return material


async def collect_native_subagent_pending(agent, saver, root_config, root_pending):
    """Read an interrupted dynamic task child through its frozen child schema."""
    source = _require_native_subagent_root(saver, root_config, agent, root_pending)
    namespace, subagent_type, child_graph = _native_subagent_position(agent, root_pending)
    child_config = {"configurable": {"thread_id": source.binding.thread_id,
        "checkpoint_ns": namespace, CONFIG_KEY_CHECKPOINTER: saver}}
    snapshot = await child_graph.aget_state(child_config, subgraphs=True)
    original = await saver.aget_tuple(snapshot.config)
    read = _native_subagent_pending_material(root_pending, saver, namespace, subagent_type, snapshot, original)
    logger.info("framework_native_subagent_pending_read", extra={
        "binding_id": source.binding.binding_id, "task_id": source.task_id,
        "root_checkpoint_id": read.root_checkpoint_id, "child_checkpoint_id": read.checkpoint_id,
        "checkpoint_namespace": read.checkpoint_namespace, "subagent_type": read.subagent_type,
        "child_task_count": len(read.snapshot.tasks)})
    return read


def validate_native_subagent_position(binding, root_pending, child_pending):
    """Require one task delegation and identical native parent and child interrupts."""
    from langchain_core.messages import AIMessage

    root = root_pending.snapshot
    _require(root_pending.proof.binding_fingerprint == binding.fingerprint
        and root_pending.proof.thread_id == binding.thread_id
        and root_pending.proof.checkpoint_namespace == ""
        and root.next == ("tools",) and len(root.tasks) == 1,
        "Paused subagent callback has no exact native root task position")
    task = root.tasks[0]
    messages = root.values.get("messages", [])
    source_message = next((message for message in reversed(messages) if isinstance(message, AIMessage)), None)
    _require(task.name == "tools" and task.error is None and task.interrupts
        and source_message is not None and not source_message.invalid_tool_calls
        and len(source_message.tool_calls) == 1,
        "Paused subagent callback has no matching interrupted root task call")
    call, = source_message.tool_calls
    expected_namespace = f"tools:{task.id}"
    _require(call.get("name") == "task" and call.get("id")
        and isinstance(call.get("args"), dict)
        and call["args"].get("subagent_type") == child_pending.subagent_type
        and child_pending.root_checkpoint_id == root_pending.proof.checkpoint_id
        and child_pending.root_task_id == task.id
        and child_pending.checkpoint_namespace == expected_namespace,
        "Paused subagent callback differs from its native task or child checkpoint position")
    child_interrupts = tuple(item for child_task in child_pending.snapshot.tasks
        for item in child_task.interrupts)
    # A matching set of IDs can hide duplicated or replaced interrupt payloads.
    _require(child_pending.snapshot.next and child_interrupts
        and all(item.id for item in child_interrupts)
        and len({item.id for item in child_interrupts}) == len(child_interrupts)
        and tuple(task.interrupts) == child_interrupts,
        "Paused subagent callback has no matching root and child native interrupt")
    return task, call


def validate_native_subagent_callback_position(binding, root_pending, child_pending, callback_events):
    """Compare callbacks to native positions; durable ACKs are checked separately."""
    from langgraph.pregel._algo import task_path_str

    task, call = validate_native_subagent_position(binding, root_pending, child_pending)
    _require(isinstance(callback_events, (list, tuple)) and len(callback_events) == 2,
        "Paused subagent callback lifecycle is incomplete")
    started, paused = callback_events
    expected_fields = {"type", "name", "run_id", "parent_run_id", "tool_call_id",
        "checkpoint_namespace", "task_path"}
    _require(all(isinstance(item, dict) and set(item) == expected_fields
            and all(isinstance(value, str) for value in item.values()) for item in callback_events)
        and started.get("type") == "started" and paused.get("type") == "paused"
        and started.get("run_id") and started.get("run_id") == paused.get("run_id")
        and all(started.get(key) and started.get(key) == paused.get(key)
            for key in ("name", "parent_run_id", "tool_call_id", "checkpoint_namespace", "task_path"))
        and started.get("name") == child_pending.subagent_type
        and started.get("tool_call_id") == call["id"]
        and started.get("checkpoint_namespace") == child_pending.checkpoint_namespace
        and started.get("task_path") == task_path_str(tuple(task.path)),
        "Paused subagent callback differs from its exact native task position")
    return tuple(deepcopy(callback_events))


def _native_subagent_pending_material(root_pending, saver, namespace, subagent_type, snapshot, original):
    source = saver.runtime_source
    exact = (snapshot.config or {}).get("configurable", {})
    _require(exact.get("thread_id") == source.binding.thread_id
        and exact.get("checkpoint_ns") == namespace and exact.get("checkpoint_id"),
        "Native child snapshot differs from its dynamic task namespace")
    _require(original is not None and original.checkpoint.get("id") == exact["checkpoint_id"]
        and original.config.get("configurable", {}).get("checkpoint_id") == exact["checkpoint_id"],
        "Native child pending has no matching original checkpoint")
    _require(snapshot.next and snapshot.tasks,
        "Native child checkpoint is not pending")
    return NativeSubagentPendingRead(root_checkpoint_id=root_pending.proof.checkpoint_id,
        root_task_id=root_pending.snapshot.tasks[0].id, checkpoint_namespace=namespace,
        subagent_type=subagent_type, checkpoint_id=exact["checkpoint_id"],
        checkpoint_sha256=_native_hash(saver.serde, original.checkpoint),
        snapshot_sha256=_native_hash(saver.serde, _snapshot_material(snapshot)),
        pending_writes_sha256=_native_hash(saver.serde, original.pending_writes),
        snapshot=deepcopy(snapshot))


def checkpoint_ancestor_positions(head, parents):
    """Follow the same parent links as framework_consistent_backup._read_backup_closure."""
    ancestors = {}
    current = head
    while current:
        _require(current in parents and current not in ancestors,
            "Subagent checkpoint ancestry is incomplete or cyclic")
        ancestors[current] = len(ancestors)
        current = parents[current]
    return ancestors


def read_completed_subagents(cur, settings, source, preparation, root, callbacks):
    """Bind completed sibling callbacks to consumed parent writes and frozen child heads."""
    from langchain_core.messages import ToolMessage
    from psycopg import sql
    from src.application.deep_agents.native_terminal import require_closed_native_messages
    from src.application.runtime.framework_native_schema import native_source_graph

    if not callbacks:
        return ()
    # turn_projection has already authenticated matching start/end identities.
    completed = [item for item in callbacks if item["type"] == "completed"]
    namespaces = {item.get("checkpoint_namespace") for item in completed}
    _require(len(callbacks) == 2 * len(completed) and len(namespaces) == len(completed)
        and all(ns and ns.startswith("tools:") and "|" not in ns for ns in namespaces),
        "Earlier subagent lifecycle lacks a unique completed native position")
    binding = source.binding
    schema = settings.deep_agents.checkpoint_schema
    cur.execute(sql.SQL("SELECT checkpoint_id,parent_checkpoint_id FROM {} "
        "WHERE thread_id=%s AND checkpoint_ns=%s").format(sql.Identifier(schema, "checkpoints")),
        (binding.thread_id, binding.checkpoint_namespace))
    ancestors = checkpoint_ancestor_positions(root.proof.checkpoint_id,
        {row["checkpoint_id"]: row["parent_checkpoint_id"] for row in cur.fetchall()})
    results = []
    with native_source_graph(cur, settings, source, preparation) as (graph, reader):
        for callback in completed:
            namespace = callback["checkpoint_namespace"]
            task_id = namespace.removeprefix("tools:")
            cur.execute(sql.SQL("SELECT checkpoint_id,task_path,type,blob FROM {} WHERE thread_id=%s "
                "AND checkpoint_ns=%s AND task_id=%s AND channel='messages'").format(
                    sql.Identifier(schema, "checkpoint_writes")),
                (binding.thread_id, binding.checkpoint_namespace, task_id))
            rows = cur.fetchall()
            _require(len(rows) == 1 and ancestors.get(rows[0]["checkpoint_id"], 0) > 0
                and rows[0]["task_path"] == callback["task_path"],
                "Completed subagent has no exact consumed parent task write")
            row, = rows
            value = reader.serde.loads_typed((row["type"], bytes(row["blob"])))
            values = value if isinstance(value, list) else [value]
            _require(len(values) == 1 and isinstance(values[0], ToolMessage)
                and values[0].tool_call_id == callback["tool_call_id"]
                and values[0] in root.snapshot.values["messages"],
                "Completed subagent parent result differs from the original task write")
            child_graph = graph.native_subagent_schema(callback["name"])
            snapshot = child_graph.get_state({"configurable": {"thread_id": binding.thread_id,
                "checkpoint_ns": namespace, CONFIG_KEY_CHECKPOINTER: reader}}, subgraphs=True)
            position = snapshot.config["configurable"]
            _require(position.get("thread_id") == binding.thread_id and position.get("checkpoint_ns") == namespace
                and position.get("checkpoint_id") and not snapshot.next and not snapshot.tasks,
                "Completed subagent has no exact terminal checkpoint")
            original = reader.get_tuple(snapshot.config)
            _require(original is not None and original.checkpoint.get("id") == position["checkpoint_id"]
                and not original.pending_writes, "Completed subagent terminal writes are unresolved")
            require_closed_native_messages(snapshot.values.get("messages"))
            results.append(NativeCompletedSubagentRead(checkpoint_namespace=namespace,
                subagent_type=callback["name"], checkpoint_id=position["checkpoint_id"],
                tool_call_id=callback["tool_call_id"], root_write_checkpoint_id=row["checkpoint_id"],
                checkpoint_sha256=_native_hash(reader.serde, original.checkpoint),
                pending_writes_sha256=_native_hash(reader.serde, original.pending_writes),
                snapshot=deepcopy(snapshot)))
    logger.info("framework_completed_subagent_originals_read", extra={
        "binding_id": binding.binding_id, "task_id": source.task_id, "child_count": len(results)})
    return tuple(results)


def _require_native_subagent_root(saver, root_config, agent, root_pending):
    source = getattr(saver, "runtime_source", None)
    _require(source is not None, "Native subagent inspection requires a bound saver")
    configurable = (root_config or {}).get("configurable", {})
    _require(configurable.get("thread_id") == source.binding.thread_id
        and not configurable.get("checkpoint_ns"),
        "Native subagent inspection requires its bound root thread")
    _require(root_pending.proof.checkpoint_namespace == ""
        and root_pending.snapshot.config.get("configurable", {}).get("checkpoint_id")
        == root_pending.proof.checkpoint_id,
        "Native subagent inspection has no exact root pending proof")
    return source


def _native_subagent_position(agent, root_pending):
    from langchain_core.messages import AIMessage

    root = root_pending.snapshot
    _require(len(root.tasks) == 1 and root.tasks[0].name == "tools"
        and root.tasks[0].error is None,
        "Native subagent inspection requires one unresolved root task-tool call")
    parent_task = root.tasks[0]
    messages = root.values.get("messages", [])
    source_message = next((item for item in reversed(messages) if isinstance(item, AIMessage)), None)
    _require(source_message is not None and source_message.id and not source_message.invalid_tool_calls
        and len(source_message.tool_calls) == 1,
        "Unresolved root task has no unique original model tool call")
    call, = source_message.tool_calls
    _require(call.get("name") == "task" and call.get("id")
        and isinstance(call.get("args"), dict),
        "Unresolved root task does not match a Deep Agents task call")
    subagent_type = call["args"].get("subagent_type")
    _require(isinstance(subagent_type, str) and subagent_type,
        "Unresolved task call has no declared subagent type")
    schema_factory = getattr(agent, "native_subagent_schema", None)
    _require(callable(schema_factory), "Frozen native schema has no dynamic subagent selector")
    namespace = f"tools:{parent_task.id}"
    return namespace, subagent_type, schema_factory(subagent_type)


def read_native_subagent_pending_original(cur, settings, source, root_proof, expected, preparation):
    """Recheck the dynamic child head with the same frozen schema and transaction."""
    current = collect_native_subagent_pending_in_transaction(cur, settings, source, root_proof, preparation)
    if current != expected:
        logger.warning("framework_native_subagent_pending_original_rejected", extra={
            "binding_id": source.binding.binding_id, "task_id": source.task_id,
            "error_type": "child_position_changed"})
        raise FrameworkMessageStageRecoveryRequired(
            "Original native child head, tasks or writes changed before recheck")
    return current


def collect_native_subagent_pending_in_transaction(cur, settings, source, root_proof, preparation):
    """Derive the child from the verified current root without an in-memory child hint."""
    from src.application.runtime.framework_native_schema import native_source_graph

    try:
        proof = NativePendingProof.model_validate(root_proof.model_dump(mode="json")
            if isinstance(root_proof, NativePendingProof) else root_proof)
        _require(proof.binding_fingerprint == source.binding.fingerprint
            and proof.thread_id == source.binding.thread_id and proof.checkpoint_namespace == "",
            "Original native subagent proof differs from its bound root")
        config = {"configurable": {"thread_id": source.binding.thread_id,
            "checkpoint_id": proof.checkpoint_id}}
        with native_source_graph(cur, settings, source, preparation) as (graph, reader):
            root_snapshot = graph.get_state(_pending_config(reader, config), subgraphs=True)
            root_tuple = reader.get_tuple(root_snapshot.config)
            root_read = _pending_read(graph, reader, config, root_snapshot, root_tuple)
            _require(root_read.proof == proof,
                "Original native root pending changed before child recheck")
            namespace, subagent_type, child_graph = _native_subagent_position(graph, root_read)
            child_config = {"configurable": {"thread_id": source.binding.thread_id,
                "checkpoint_ns": namespace}}
            child_snapshot = child_graph.get_state({
                "configurable": {**child_config["configurable"],
                    CONFIG_KEY_CHECKPOINTER: reader}}, subgraphs=True)
            child_tuple = reader.get_tuple(child_snapshot.config)
            current = _native_subagent_pending_material(
                root_read, reader, namespace, subagent_type, child_snapshot, child_tuple)
    except (FrameworkMessageStageRecoveryRequired, ValueError) as exc:
        logger.warning("framework_native_subagent_pending_original_rejected", extra={
            "binding_id": source.binding.binding_id, "task_id": source.task_id,
            "error_type": type(exc).__name__})
        if isinstance(exc, ValueError):
            raise FrameworkMessageStageRecoveryRequired(
                "Original native subagent proof or schema is unsupported") from exc
        raise
    logger.info("framework_native_subagent_pending_original_read", extra={
        "binding_id": source.binding.binding_id, "task_id": source.task_id,
        "root_checkpoint_id": proof.checkpoint_id, "child_checkpoint_id": current.checkpoint_id,
        "checkpoint_namespace": current.checkpoint_namespace})
    return current


def _pending_config(saver, config):
    source = getattr(saver, "runtime_source", None)
    _require(source is not None, "Native pending inspection requires a bound saver")
    location = (config or {}).get("configurable", {})
    _require(location.get("thread_id") == source.binding.thread_id and not location.get("checkpoint_ns"),
        "Native pending config differs from its bound root thread")
    # Fixed SDK applies pending writes only to a latest read. An explicit
    # reference is an expected head, never a historical projection selector.
    latest = deepcopy(config)
    latest["configurable"].pop("checkpoint_id", None)
    return latest


def _pending_read(agent, saver, config, snapshot, original):
    """One lossless materialisation rule for asynchronous and transactional reads."""
    from src.runtime.framework_event_completion import CHECKPOINT_PREFIX_KEY

    source = saver.runtime_source
    binding = source.binding
    exact = (snapshot.config or {}).get("configurable", {})
    checkpoint_id = exact.get("checkpoint_id")
    _require(checkpoint_id and exact.get("thread_id") == binding.thread_id
        and not exact.get("checkpoint_ns") and snapshot.next and snapshot.tasks,
        "Native pending has no exact root checkpoint or unfinished tasks")
    location = config["configurable"]
    _require(not location.get("checkpoint_id") or location["checkpoint_id"] == checkpoint_id,
        "Native pending reference is no longer the current checkpoint")
    _require((snapshot.metadata or {}).get("source") == "loop",
        "Native pending is not an original graph execution checkpoint")
    _require(original is not None and original.checkpoint.get("id") == checkpoint_id
        and original.config.get("configurable", {}).get("checkpoint_id") == checkpoint_id,
        "Native pending has no matching original checkpoint")
    proof = NativePendingProof(binding_fingerprint=binding.fingerprint, thread_id=binding.thread_id,
        checkpoint_id=checkpoint_id, checkpoint_sha256=_native_hash(saver.serde, original.checkpoint),
        snapshot_sha256=_native_hash(saver.serde, _snapshot_material(snapshot)),
        pending_writes_sha256=_native_hash(saver.serde, original.pending_writes),
        next_nodes=snapshot.next, task_count=len(snapshot.tasks),
        pending_write_count=len(original.pending_writes),
        serializer=type(saver.serde).__module__ + "." + type(saver.serde).__qualname__,
        uncheckpointed_channels=tuple(sorted(key for key, channel in agent.channels.items()
            if isinstance(channel, UntrackedValue))))
    return NativePendingRead(proof=proof, snapshot=deepcopy(snapshot),
        checkpoint_timestamp=original.checkpoint.get("ts"),
        checkpoint_event_prefix=deepcopy(original.metadata.get(CHECKPOINT_PREFIX_KEY)))


async def collect_native_pending(agent, saver, config) -> NativePendingRead:
    """Inspect root originals; errors and settled sibling writes remain intact."""
    try:
        latest = _pending_config(saver, config)
        snapshot = await agent.aget_state(latest, subgraphs=True)
        original = await saver.aget_tuple(snapshot.config)
        read = _pending_read(agent, saver, config, snapshot, original)
    except FrameworkMessageStageRecoveryRequired:
        logger.warning("framework_native_pending_rejected", extra={
            "binding_id": saver.runtime_source.binding.binding_id if getattr(saver, "runtime_source", None) else None})
        raise
    logger.info("framework_native_pending_read", extra={"binding_id": saver.runtime_source.binding.binding_id,
        "checkpoint_id": read.proof.checkpoint_id, "task_count": read.proof.task_count,
        "pending_write_count": read.proof.pending_write_count})
    return read


def read_native_pending_head(graph, reader, config):
    """Read the current root on a borrowed native_source_graph connection."""
    snapshot = graph.get_state(_pending_config(reader, config), subgraphs=True)
    return _pending_read(graph, reader, config, snapshot, reader.get_tuple(snapshot.config))


def read_native_pending_original(cur, settings, source, proof, preparation):
    """Re-read the exact current head on the caller's existing transaction.

    No upstream counterpart (checked: native_terminal same-connection recheck,
    pinned SDK latest pending-write projection, v4 §10.1): admission cannot
    trust an earlier asynchronous read or reopen a historical head for rights.
    The returned material itself still grants no execution or successor.
    """
    from src.application.runtime.framework_native_schema import native_source_graph

    try:
        proof = NativePendingProof.model_validate(proof.model_dump(mode="json")
            if isinstance(proof, NativePendingProof) else proof)
        _require(proof.binding_fingerprint == source.binding.fingerprint
            and proof.thread_id == source.binding.thread_id and proof.checkpoint_namespace == "",
            "Original native pending proof differs from its bound source")
        config = {"configurable": {"thread_id": source.binding.thread_id, "checkpoint_id": proof.checkpoint_id}}
        with native_source_graph(cur, settings, source, preparation) as (graph, reader):
            read = read_native_pending_head(graph, reader, config)
            _require(read.proof == proof, "Original native pending head, tasks or writes changed before admission")
    except (FrameworkMessageStageRecoveryRequired, ValueError) as exc:
        logger.warning("framework_native_pending_original_rejected", extra={"binding_id": source.binding.binding_id,
            "task_id": source.task_id, "error_type": type(exc).__name__})
        if isinstance(exc, ValueError):
            raise FrameworkMessageStageRecoveryRequired("Original native pending proof or schema is unsupported") from exc
        raise
    logger.info("framework_native_pending_original_read", extra={"binding_id": source.binding.binding_id,
        "task_id": source.task_id, "checkpoint_id": proof.checkpoint_id, "task_count": proof.task_count})
    return read
