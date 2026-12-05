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


async def collect_native_pending(agent, saver, config) -> NativePendingRead:
    """Inspect a root checkpoint without resolving errors, effects or approval.

    A supplied checkpoint ID must still be the current head. Admission must
    separately recheck these originals under its application locks. Neither
    errors nor settled sibling writes are erased.
    """
    source = getattr(saver, "runtime_source", None)
    _require(source is not None, "Native pending inspection requires a bound saver")
    binding = source.binding
    try:
        location = (config or {}).get("configurable", {})
        _require(location.get("thread_id") == binding.thread_id and not location.get("checkpoint_ns"),
            "Native pending config differs from its bound root thread")
        # Pregel.aget_state(1.2.12) applies pending writes only when the input
        # has no checkpoint_id. Use that one projection for every read; an
        # explicit reference is an expected head, never a historical selector.
        latest = deepcopy(config)
        latest["configurable"].pop("checkpoint_id", None)
        snapshot = await agent.aget_state(latest, subgraphs=True)
        exact = (snapshot.config or {}).get("configurable", {})
        checkpoint_id = exact.get("checkpoint_id")
        _require(checkpoint_id and exact.get("thread_id") == binding.thread_id
            and not exact.get("checkpoint_ns") and snapshot.next and snapshot.tasks,
            "Native pending has no exact root checkpoint or unfinished tasks")
        _require(not location.get("checkpoint_id") or location["checkpoint_id"] == checkpoint_id,
            "Native pending reference is no longer the current checkpoint")
        _require((snapshot.metadata or {}).get("source") == "loop",
            "Native pending is not an original graph execution checkpoint")
        original = await saver.aget_tuple(snapshot.config)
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
    except FrameworkMessageStageRecoveryRequired:
        logger.warning("framework_native_pending_rejected", extra={"binding_id": binding.binding_id})
        raise
    logger.info("framework_native_pending_read", extra={"binding_id": binding.binding_id,
        "checkpoint_id": proof.checkpoint_id, "task_count": proof.task_count,
        "pending_write_count": proof.pending_write_count})
    from src.runtime.framework_event_completion import CHECKPOINT_PREFIX_KEY

    return NativePendingRead(proof=proof, snapshot=deepcopy(snapshot),
        checkpoint_timestamp=original.checkpoint.get("ts"),
        checkpoint_event_prefix=deepcopy(original.metadata.get(CHECKPOINT_PREFIX_KEY)))
