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
            snapshot = graph.get_state(_pending_config(reader, config), subgraphs=True)
            original = reader.get_tuple(snapshot.config)
            read = _pending_read(graph, reader, config, snapshot, original)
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
