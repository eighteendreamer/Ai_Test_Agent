"""Completion material for the Runtime graph event_log, not Session finalization.

No upstream counterpart (checked: Session event ACK/projection transactions,
LangGraph 1.2.12 aget_state, v4 §9.2): a native checkpoint cannot declare our
callback event collection complete. The event table retains completion and
original rows; checkpoint metadata binds only the already acknowledged prefix.
Neither material admits a successor or authorizes graph/tool execution.
"""
from __future__ import annotations

from dataclasses import dataclass
from contextlib import nullcontext
from datetime import datetime
import logging
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from src.application.deep_agents.native_terminal import NativeTerminalProof
from src.runtime.framework_application_projection import _event_row_hash, _require_event_intent
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.schemas.framework_approval import approval_value_hash
from src.schemas.session import ExecutionEvent
from src.schemas.runtime_binding import RuntimeCheckpointSource

logger = logging.getLogger(__name__)


EVENT_TYPE = "runtime.event_log_completed"
CHECKPOINT_PREFIX_KEY = "framework_checkpoint_event_prefix"


def _require(condition, message):
    if not condition:
        raise FrameworkMessageStageRecoveryRequired(message)


def completion_event_id(binding):
    # One declaration per bound Turn, not one per retry/checkpoint candidate.
    return str(uuid5(NAMESPACE_URL, "enterprise-qa:runtime-event-log:" + binding.fingerprint))


class RuntimeEventReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: str = Field(min_length=1)
    timestamp: str
    event_sequence: int = Field(ge=1)
    intent_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    row_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RuntimeEventCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    scope: Literal["runtime_graph_event_log_only"] = "runtime_graph_event_log_only"
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    native_terminal: NativeTerminalProof
    task_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    owner_epoch: int = Field(ge=1)
    worker_id: str = Field(min_length=1)
    returned_event_offset: int = Field(ge=0)
    events: list[RuntimeEventReference] = Field(min_length=1)
    completion_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def verify(self):
        if self.completion_sha256 != approval_value_hash(self.model_dump(mode="json", exclude={"completion_sha256"})):
            raise ValueError("Runtime event completion digest differs")
        if (self.returned_event_offset >= len(self.events)
            or len({item.event_id for item in self.events}) != len(self.events)
            or any(a.event_sequence >= b.event_sequence for a, b in zip(self.events, self.events[1:]))):
            raise ValueError("Runtime event completion has no ordered original collection")
        return self


class RuntimeInheritedPrefixReference(BaseModel):
    """An immutable ancestor reference, never execution or replay authority."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: RuntimeCheckpointSource
    checkpoint_id: str = Field(min_length=1)
    checkpoint_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    prefix_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class RuntimeCheckpointEventPrefix(BaseModel):
    """An atomic ACK-prefix binding, never a graph/application completion grant."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1, 2, 3]
    scope: Literal["checkpoint_graph_event_prefix_only"] = "checkpoint_graph_event_prefix_only"
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    graph_input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    task_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    owner_epoch: int = Field(ge=1, strict=True)
    worker_id: str = Field(min_length=1)
    checkpoint_id: str = Field(min_length=1)
    checkpoint_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    checkpoint_timestamp: str = Field(min_length=1)
    returned_event_offset: int = Field(ge=0, strict=True)
    events: list[RuntimeEventReference] = Field(min_length=1)
    prefix_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    root_model_budget_material: dict[str, Any] | None = None
    inherited_prefix: RuntimeInheritedPrefixReference | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_prefix(self, handler):
        value = handler(self)
        if self.schema_version == 1:
            value.pop("root_model_budget_material", None)
        if self.schema_version < 3:
            value.pop("inherited_prefix", None)
        return value

    @model_validator(mode="before")
    @classmethod
    def require_version(cls, value):
        if isinstance(value, dict) and type(value.get("schema_version")) is not int:
            raise ValueError("Checkpoint event prefix requires its explicit integer version")
        return value

    @model_validator(mode="after")
    def verify(self):
        if ((self.schema_version == 1 and self.root_model_budget_material is not None)
            or (self.schema_version in {2, 3} and self.root_model_budget_material is None)
            or (self.schema_version < 3 and self.inherited_prefix is not None)
            or (self.schema_version == 3 and self.inherited_prefix is None)
            or self.prefix_sha256 != approval_value_hash(self.model_dump(mode="json", exclude={"prefix_sha256"}))
            or self.returned_event_offset >= len(self.events)
            or len({item.event_id for item in self.events}) != len(self.events)
            or any(a.event_sequence >= b.event_sequence for a, b in zip(self.events, self.events[1:]))
            or datetime.fromisoformat(self.checkpoint_timestamp).utcoffset() is None):
            raise ValueError("Checkpoint event prefix has changed or unsupported material")
        return self


@dataclass(frozen=True)
class RuntimeEventCompletionRead:
    completion: RuntimeEventCompletion
    event_log: list[dict[str, Any]]


@dataclass(frozen=True)
class RuntimeTerminalEventRead:
    """Verified originals plus derived intents, not a persisted declaration."""
    completion: RuntimeEventCompletion | None
    checkpoint_event_prefix: RuntimeCheckpointEventPrefix | None
    event_log: list[dict[str, Any]]
    returned_event_offset: int


def _require_terminal(binding, raw):
    terminal = NativeTerminalProof.model_validate(raw)
    _require(terminal.binding_fingerprint == binding.fingerprint and terminal.thread_id == binding.thread_id
        and terminal.checkpoint_namespace == "", "Runtime event completion native terminal binding differs")
    return terminal


def _require_log(binding, event_log, offset):
    _require_ordered_log(binding, event_log, offset)
    _require(event_log[-1]["type"] == "runtime.turn_completed"
        and all(item["type"] != "runtime.turn_completed" for item in event_log[:-1]),
        "Runtime event completion has no original completed boundary")


def _require_ordered_log(binding, event_log, offset):
    _require(type(offset) is int and 0 <= offset < len(event_log), "Runtime event completion return offset differs")
    ids = [item["id"] for item in event_log]
    _require(len(set(ids)) == len(ids) and completion_event_id(binding) not in ids,
        "Runtime event completion contains duplicate or recursive identities")
    for step, item in enumerate(event_log, start=1):
        _require(set(item) == {"id", "timestamp", "type", "payload"}
            and item["payload"].get("turn_id") == binding.turn_id and item["payload"].get("step") == step
            and item["type"] != EVENT_TYPE,
            "Runtime event completion contains a foreign or unordered graph event")


def _event_rows(cur, settings, session_id, ids, *, schema=""):
    cur.execute(f"SELECT id,session_id,type,timestamp,payload,event_sequence FROM {schema}{settings.database.postgres_event_table} "
        "WHERE session_id=%s AND id=ANY(%s) ORDER BY event_sequence FOR UPDATE", (session_id, ids))
    return {row["id"]: dict(row) for row in cur.fetchall()}


def _producer_claim_sequence(cur, settings, binding, material, *, schema=""):
    # Use the already-persisted claim/attempt journal, not a hash as authority.
    # Current owner state may have moved on; original attempts remain facts.
    cur.execute(f"SELECT event.event_sequence FROM {schema}{settings.database.postgres_agent_task_table} task "
        f"JOIN {schema}{settings.database.postgres_agent_attempt_table} attempt ON attempt.task_id=task.id "
        f"JOIN {schema}{settings.database.postgres_event_table} event ON event.session_id=task.session_id "
        "AND event.type='agent_task.claimed' AND event.payload->>'task_id'=task.id "
        "AND event.payload->>'binding_id'=%s AND event.payload->>'owner_epoch'=%s "
        "AND event.payload->'_harness_context'->>'attempt_id'=attempt.id "
        "AND event.payload->'_harness_context'->>'worker_id'=attempt.worker_id "
        "WHERE task.id=%s AND task.session_id=%s AND task.turn_id=%s AND task.runtime_binding=%s::jsonb "
        "AND attempt.id=%s AND attempt.worker_id=%s",
        (binding.binding_id, str(material.owner_epoch), material.task_id, binding.session_id, binding.turn_id,
            binding.model_dump_json(), material.attempt_id, material.worker_id))
    rows = cur.fetchall()
    _require(len(rows) == 1, "Runtime event completion has no original bound producer claim")
    return rows[0]["event_sequence"]


def _require_producer(cur, settings, binding, material, *, schema="", inherited_checkpoints=()):
    sequence = _producer_claim_sequence(cur, settings, binding, material, schema=schema)
    if isinstance(material, RuntimeCheckpointEventPrefix) and material.schema_version == 3:
        reference = _inherited_prefix_reference(cur, settings, binding, material, schema=schema,
            inherited_checkpoints=inherited_checkpoints)
        _require(material.inherited_prefix == reference,
            "Inherited checkpoint prefix differs from its admitted ancestor")
        _require(sequence > material.events[-1].event_sequence,
            "Inherited checkpoint prefix is not a pre-claim event boundary")
    else:
        _require(sequence < material.events[-1].event_sequence,
            "Runtime event completion has no original bound producer claim")


def _read_ancestor_checkpoint(cur, settings, source, checkpoint_id):
    """Use the same official source-only reader on the caller's transaction."""
    from psycopg import sql
    from psycopg.rows import dict_row
    from src.application.deep_agents.checkpoint_provider import checkpoint_serializer
    from src.application.deep_agents.fenced_postgres_saver import BoundPostgresReader
    from src.infrastructure.sqlalchemy_runtime import SQLAlchemyCursor

    scope = cur.postgres_driver_connection() if isinstance(cur, SQLAlchemyCursor) else nullcontext(cur.connection)
    with scope as connection, connection.cursor(row_factory=dict_row) as native_cur:
        native_cur.execute("SELECT current_setting('search_path') AS path")
        path = native_cur.fetchone()["path"]
        native_cur.execute("SELECT set_config('search_path', %s, true)",
            (sql.Identifier(settings.deep_agents.checkpoint_schema).as_string(connection),))
        try:
            reader = BoundPostgresReader(connection, source=source, serde=checkpoint_serializer())
            return reader.get_tuple({"configurable": {
                "thread_id": source.binding.thread_id, "checkpoint_id": checkpoint_id}}), reader.serde
        finally:
            native_cur.execute("SELECT set_config('search_path', %s, true)", (path,))


def _event_admission_sequence(cur, settings, binding, link, *, schema=""):
    cur.execute(f"SELECT event_sequence,payload FROM {schema}{settings.database.postgres_event_table} "
        "WHERE session_id=%s AND type='framework.message_recover_queued' "
        "AND payload->>'task_id'=%s AND payload->>'predecessor_task_id'=%s AND payload->>'binding_id'=%s",
        (binding.session_id, link.task_id, link.predecessor_task_id, binding.binding_id))
    admissions = cur.fetchall()
    _require(len(admissions) == 1 and admissions[0]["payload"].get("native_event_references_sha256")
        == approval_value_hash(link.native_event_references),
        "Inherited prefix has no matching original recovery admission audit")
    admission = admissions[0]
    if link.pending_sha256_version == 8:
        payload = admission["payload"]
        _require(payload.get("predecessor_attempt_id") == link.predecessor_attempt_id
            and payload.get("origin_task_id") == link.pending_source.task_id
            and payload.get("turn_id") == binding.turn_id
            and payload.get("resume_phase") == link.resume_phase
            and payload.get("pause_request_inherited") is True,
            "Child pause projection differs from its original recovery admission")
    return admission["event_sequence"]


def _inherited_prefix_reference(cur, settings, binding, material, *, schema="", inherited_checkpoints=()):
    """Prove inherited ACKs through an admitted native recovery and its ancestor.

    No upstream counterpart (checked: stage recovery links, native_pending,
    checkpoint ACK prefixes, v4 §10.1): a successor may checkpoint before any
    new callback. An earlier graph event is not evidence of its own claim;
    retain that temporal rule for ordinary producers and prove this ancestry.
    """
    from src.application.deep_agents.native_pending import NativePendingProof
    from src.application.deep_agents.native_terminal import _native_hash
    from src.runtime.framework_message_stages import message_stage_table, validate_message_stage

    table = schema + message_stage_table(settings)
    cur.execute("SELECT to_regclass(%s) AS relation", (table,))
    _require(cur.fetchone()["relation"] is not None, "Inherited prefix has no recovery stage store")
    cur.execute(f"SELECT record FROM {table} WHERE binding_id=%s FOR SHARE", (binding.binding_id,))
    row = cur.fetchone()
    _require(row is not None, "Inherited prefix has no original recovery stage")
    stage = validate_message_stage(row["record"])
    ancestors = {stage.task_id}
    link = None
    for candidate in stage.recoveries:
        if candidate.task_id == material.task_id:
            link = candidate
            break
        ancestors.add(candidate.task_id)
    _require(stage.schema_version >= 51 and link is not None and link.resume_phase == "native_continuing"
        and material.graph_input_sha256 == (stage.source_manifest or {}).get("graph_input_asset", {}).get("asset_sha256"),
        "Inherited prefix has no compatible admitted native continuation")
    references = [RuntimeEventReference.model_validate(item) for item in (link.native_event_references or [])]
    _require(references == material.events,
        "Inherited prefix differs from its admitted complete event references")
    _event_admission_sequence(cur, settings, binding, link, schema=schema)
    proof = NativePendingProof.model_validate(link.native_pending_proof)
    _require(proof.binding_fingerprint == binding.fingerprint and proof.thread_id == binding.thread_id
        and proof.checkpoint_id != material.checkpoint_id and proof.checkpoint_id not in inherited_checkpoints,
        "Inherited prefix ancestor identity is foreign or cyclic")
    source = RuntimeCheckpointSource(binding=binding, task_id=material.task_id, attempt_id=material.attempt_id,
        owner_epoch=material.owner_epoch, worker_id=material.worker_id)
    checkpoint, serde = _read_ancestor_checkpoint(cur, settings, source, proof.checkpoint_id)
    _require(checkpoint is not None and _native_hash(serde, checkpoint.checkpoint) == proof.checkpoint_sha256,
        "Inherited prefix original checkpoint changed or is missing")
    prefix = RuntimeCheckpointEventPrefix.model_validate(checkpoint.metadata.get(CHECKPOINT_PREFIX_KEY))
    _require(prefix.task_id in ancestors and prefix.binding_fingerprint == binding.fingerprint
        and prefix.checkpoint_id == proof.checkpoint_id and prefix.checkpoint_sha256 == proof.checkpoint_sha256
        and prefix.checkpoint_timestamp == checkpoint.checkpoint["ts"]
        and prefix.graph_input_sha256 == material.graph_input_sha256
        and prefix.events == material.events[:len(prefix.events)]
        and prefix.returned_event_offset == material.returned_event_offset,
        "Inherited prefix does not preserve its exact original ACK boundary")
    _require_producer(cur, settings, binding, prefix, schema=schema,
        inherited_checkpoints=(*inherited_checkpoints, material.checkpoint_id))
    return RuntimeInheritedPrefixReference(source=RuntimeCheckpointSource(binding=binding,
        task_id=prefix.task_id, attempt_id=prefix.attempt_id, owner_epoch=prefix.owner_epoch, worker_id=prefix.worker_id),
        checkpoint_id=prefix.checkpoint_id, checkpoint_sha256=prefix.checkpoint_sha256, prefix_sha256=prefix.prefix_sha256)


def _event_references(cur, settings, binding, event_log, *, schema=""):
    rows = _event_rows(cur, settings, binding.session_id, [item["id"] for item in event_log], schema=schema)
    references = []
    for item in event_log:
        row = rows.get(item["id"])
        _require_event_intent(row, ExecutionEvent(session_id=binding.session_id, **item))
        references.append(dict(event_id=item["id"], timestamp=item["timestamp"], event_sequence=row["event_sequence"],
            intent_sha256=approval_value_hash(item), row_sha256=_event_row_hash(row)))
    return references


def invocation_event_offset(preparation):
    """Share the frozen invocation's event boundary between saver and result readers."""
    initial = preparation.runtime_preparation.initial_state["event_log"]
    return len(initial) - 1 if initial and initial[-1]["type"] == "turn.resumed" else 0


def checkpoint_event_prefix(cur, settings, owner, preparation, acknowledged, model_budget_material=None, *, checkpoint, serde):
    """Called ONLY by the fenced saver inside its existing owner transaction.

    No upstream counterpart (checked: PostgresSaver.put metadata support, ACK
    sink, SDK callback barrier, v4 §9.2): the SDK cannot authenticate application
    audit rows. Its metadata stores references, not a second graph state/log.
    """
    from src.application.deep_agents.native_terminal import _native_hash

    binding = owner.binding
    _require(preparation.runtime_preparation.identity.binding == binding
        and preparation.feature_flags.get("terminal_event_projection_version") == 1,
        "Checkpoint event prefix differs from its captured original preparation")
    initial = preparation.runtime_preparation.initial_state["event_log"]
    ids = {item["id"] for item in initial}
    overlap = 0
    for item in acknowledged:
        if item["id"] not in ids:
            break
        overlap += 1
    _require(overlap > 0 and acknowledged[:overlap] == initial[-overlap:],
        "Checkpoint event prefix has no acknowledged original invocation boundary")
    events = initial + acknowledged[overlap:]
    offset = invocation_event_offset(preparation)
    _require_ordered_log(binding, events, offset)
    _require(all(item["type"] not in {EVENT_TYPE, "runtime.turn_completed", "graph.plan_built"} for item in events),
        "Checkpoint event prefix cannot claim a Runtime completion")
    value = dict(schema_version=2 if model_budget_material is not None else 1,
        scope="checkpoint_graph_event_prefix_only", binding_fingerprint=binding.fingerprint,
        graph_input_sha256=preparation.asset_sha256, task_id=owner.task_id, attempt_id=owner.attempt_id,
        owner_epoch=owner.owner_epoch, worker_id=owner.worker_id, checkpoint_id=checkpoint.checkpoint["id"],
        checkpoint_sha256=_native_hash(serde, checkpoint.checkpoint), checkpoint_timestamp=checkpoint.checkpoint["ts"],
        returned_event_offset=offset, events=_event_references(cur, settings, binding, events, schema="public."))
    if model_budget_material is not None:
        value["root_model_budget_material"] = model_budget_material
    material = RuntimeCheckpointEventPrefix(**value, prefix_sha256=approval_value_hash(value))
    sequence = _producer_claim_sequence(cur, settings, binding, material, schema="public.")
    if sequence > material.events[-1].event_sequence:
        reference = _inherited_prefix_reference(cur, settings, binding, material, schema="public.")
        value.update(schema_version=3, inherited_prefix=reference.model_dump(mode="json"))
        material = RuntimeCheckpointEventPrefix(**value, prefix_sha256=approval_value_hash(value))
        logger.info("framework_checkpoint_prefix_inherited", extra={"binding_id": binding.binding_id,
            "task_id": owner.task_id, "source_task_id": reference.source.task_id,
            "checkpoint_id": material.checkpoint_id, "source_checkpoint_id": reference.checkpoint_id})
    _require_producer(cur, settings, binding, material, schema="public.")
    return material


def read_checkpoint_event_prefix(cur, settings, source, preparation, native):
    """Read original ACK rows for this exact native checkpoint; no writes/rights."""
    from src.schemas.framework_graph_input import FrameworkPreparedGraphInputAsset, parse_graph_input_asset

    check_phase = "prefix_schema"
    try:
        material = RuntimeCheckpointEventPrefix.model_validate(native.checkpoint_event_prefix)
        check_phase = "original_input"
        # Frozen models can still contain caller-mutated nested dictionaries.
        # Reparse the actual contents, not just their retained digest string.
        preparation = parse_graph_input_asset(preparation)
        _require(isinstance(preparation, FrameworkPreparedGraphInputAsset)
            and preparation.feature_flags.get("terminal_event_projection_version") == 1,
            "Checkpoint event prefix requires its original prepared event rules")
        check_phase = "native_source"
        from src.application.deep_agents.native_pending import NativePendingRead, NativePendingProof

        if isinstance(native, NativePendingRead):
            checkpoint = NativePendingProof.model_validate(native.proof.model_dump(mode="json"))
            _require(checkpoint.binding_fingerprint == source.binding.fingerprint
                and checkpoint.thread_id == source.binding.thread_id and checkpoint.checkpoint_namespace == "",
                "Checkpoint event prefix native pending binding differs")
        else:
            checkpoint = _require_terminal(source.binding, native.proof.model_dump(mode="json"))
        _require((material.binding_fingerprint, material.task_id, material.attempt_id, material.owner_epoch, material.worker_id)
            == (source.binding.fingerprint, source.task_id, source.attempt_id, source.owner_epoch, source.worker_id)
            and material.graph_input_sha256 == preparation.asset_sha256
            and preparation.runtime_preparation.identity.binding == source.binding
            and material.checkpoint_id == checkpoint.checkpoint_id and material.checkpoint_sha256 == checkpoint.checkpoint_sha256
            and material.checkpoint_timestamp == native.checkpoint_timestamp,
            "Checkpoint event prefix differs from its exact original source or checkpoint")
        check_phase = "producer_claim"
        _require_producer(cur, settings, source.binding, material)
        check_phase = "original_events"
        events = _read_event_references(cur, settings, source.binding, material.events)
        check_phase = "invocation_boundary"
        _require_ordered_log(source.binding, events, material.returned_event_offset)
        initial = preparation.runtime_preparation.initial_state["event_log"]
        _require(events[:len(initial)] == initial
            and material.returned_event_offset == invocation_event_offset(preparation)
            and all(item["type"] not in {EVENT_TYPE, "runtime.turn_completed", "graph.plan_built"} for item in events),
            "Checkpoint event prefix differs from its original invocation or claims Runtime completion")
    except (FrameworkMessageStageRecoveryRequired, ValueError) as exc:
        logger.warning("framework_checkpoint_event_prefix_read_rejected", extra={
            "binding_id": source.binding.binding_id,
            "task_id": source.task_id,
            "attempt_id": source.attempt_id,
            "owner_epoch": source.owner_epoch,
            "error_type": type(exc).__name__,
            "check_phase": check_phase,
        })
        raise
    logger.info("framework_checkpoint_event_prefix_read", extra={
        "binding_id": source.binding.binding_id,
        "task_id": source.task_id,
        "attempt_id": source.attempt_id,
        "owner_epoch": source.owner_epoch,
        "event_count": len(events),
    })
    return events


def original_checkpoint_source(cur, settings, binding, task, owner_epoch):
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    cur.execute(f"SELECT worker_id FROM {settings.database.postgres_agent_attempt_table} WHERE task_id=%s AND id=%s",
        (task["id"], task["attempt_id"]))
    attempt = cur.fetchone()
    _require(attempt is not None, "Original native reader has no matching producer attempt")
    return RuntimeCheckpointSource(binding=binding, task_id=task["id"], attempt_id=task["attempt_id"],
        owner_epoch=owner_epoch, worker_id=attempt["worker_id"])


def read_terminal_event_materials(cur, settings, source, preparation, native, budget, sealed):
    """One explicit sealed/unsealed material branch; no persistence or admission.

    No upstream counterpart (checked: checkpoint prefix v1/v2, original event
    completion, shared terminal intent projector, v4 §9.2): a missing declaration
    cannot be replaced with whatever events happen to be visible. Only the exact
    checkpoint-bound ACK prefix plus frozen rules can derive the terminal suffix.
    Existing terminal rows must match that suffix; they are never overwritten.
    """
    if sealed is not None:
        _require(native.proof == sealed.completion.native_terminal, "Original result native terminal changed")
        return RuntimeTerminalEventRead(sealed.completion, None, sealed.event_log, sealed.completion.returned_event_offset)

    from src.application.deep_agents.result_projection import project_deep_agent_result
    from src.application.runtime.turn_projection import project_deep_agent_checkpoint_callback_facts, project_deep_agent_terminal_events

    phase = "checkpoint_prefix"
    try:
        events = read_checkpoint_event_prefix(cur, settings, source, preparation, native)
        prefix = RuntimeCheckpointEventPrefix.model_validate(native.checkpoint_event_prefix)
        phase = "original_budget_source"
        if prefix.root_model_budget_material is None:
            _require(not budget.calls, "Unsealed result has no original root budget material")
            material = None
        else:
            from src.application.models.framework_model_budget_projection import read_model_budget_material

            material = prefix.root_model_budget_material
            _require(read_model_budget_material(source.binding, material) == budget,
                "Unsealed result root model budget differs from its original ledger material")
        facts = project_deep_agent_checkpoint_callback_facts(preparation.runtime_preparation,
            event_log=events, returned_event_offset=prefix.returned_event_offset)
        result = project_deep_agent_result(native.values, stage=facts.adapter_stage, subagent_events=facts.subagent_events,
            native_terminal=native.proof.model_dump(mode="json"), native_checkpoint_timestamp=native.checkpoint_timestamp,
            root_model_budget=material, structured_output_version=preparation.feature_flags.get("structured_output_version"),
            summary_coverage_version=preparation.feature_flags.get("summary_coverage_version"))
        phase = "existing_terminal_events"
        intents = project_deep_agent_terminal_events(preparation.runtime_preparation, result, event_log=events)
        existing = _event_rows(cur, settings, source.binding.session_id, [item.id for item in intents])
        for intent in intents:
            if intent.id in existing:
                _require_event_intent(existing[intent.id], intent)
        # Also detect rows with unexpected identities/order. A missing suffix is
        # derivable; foreign callbacks, duplicate/completed tails are not.
        cur.execute(f"SELECT id FROM {settings.database.postgres_event_table} WHERE session_id=%s "
            "AND payload->>'turn_id'=%s AND payload ? 'step' AND event_sequence>%s ORDER BY event_sequence FOR UPDATE",
            (source.binding.session_id, source.binding.turn_id, prefix.events[-1].event_sequence))
        actual = [row["id"] for row in cur.fetchall()]
        expected = [item.id for item in intents]
        _require(actual == expected[:len(actual)]
            and all(existing[item]["event_sequence"] > prefix.events[-1].event_sequence for item in actual),
            "Unsealed result has conflicting or unbound original events after its checkpoint prefix")
        events += [dict(id=item.id, timestamp=item.timestamp.isoformat(), type=item.type, payload=item.payload) for item in intents]
        _require_log(source.binding, events, prefix.returned_event_offset)
    except (ValueError, FrameworkMessageStageRecoveryRequired) as exc:
        logger.warning("framework_unsealed_terminal_materials_rejected", extra={"binding_id": source.binding.binding_id,
            "task_id": source.task_id, "check_phase": phase, "error_type": type(exc).__name__})
        raise
    logger.info("framework_unsealed_terminal_materials_read", extra={"binding_id": source.binding.binding_id,
        "task_id": source.task_id, "checkpoint_id": native.proof.checkpoint_id,
        "existing_terminal_events": len(existing), "derived_terminal_events": len(intents),
        "root_model_budget_material": prefix.root_model_budget_material is not None})
    return RuntimeTerminalEventRead(None, prefix, events, prefix.returned_event_offset)


def seal_reconstructed_event_log(cur, tasks, source, preparation, native, budget, event_log):
    """Only an already-authorized admission may call this on its own cursor.

    No upstream counterpart (checked: Session append_event_in_transaction,
    completion_event, message recovery admission, v4 §9.4): an expired producer
    cannot write again. Admission rechecks SDK originals, then atomically saves
    deterministic intents and their declaration with its asset and successor.
    This helper obtains no lease and cannot publish or execute a successor.
    """
    from src.application.deep_agents.native_terminal import require_native_terminal_original

    require_native_terminal_original(cur, tasks._settings, source, native, preparation)
    read = read_terminal_event_materials(cur, tasks._settings, source, preparation, native, budget, None)
    _require(read.event_log == event_log, "Reconstructed result differs from its original terminal event intents")
    for item in read.event_log[len(read.checkpoint_event_prefix.events):]:
        tasks._sessions.append_event_in_transaction(cur, source.binding.session_id,
            ExecutionEvent(session_id=source.binding.session_id, **item))
    declaration = completion_event(cur, tasks._settings, source, read.event_log,
        native.proof.model_dump(mode="json"), read.returned_event_offset)
    tasks._sessions.append_event_in_transaction(cur, source.binding.session_id, declaration)
    read_completion(cur, tasks._settings, source.binding, native.proof.model_dump(mode="json"))
    logger.info("framework_reconstructed_event_log_prepared", extra={"binding_id": source.binding.binding_id,
        "original_task_id": source.task_id, "checkpoint_id": native.proof.checkpoint_id,
        "terminal_intents": len(read.event_log) - len(read.checkpoint_event_prefix.events)})
    return read


def completion_event(cur, settings, owner, event_log, native_terminal, returned_event_offset):
    """Called under the existing Session/owner transaction locks, after all ACKs."""
    binding = owner.binding
    terminal = _require_terminal(binding, native_terminal)
    _require_log(binding, event_log, returned_event_offset)
    references = _event_references(cur, settings, binding, event_log)
    value = dict(schema_version=1, scope="runtime_graph_event_log_only", binding_fingerprint=binding.fingerprint,
        native_terminal=terminal.model_dump(mode="json"), task_id=owner.task_id, attempt_id=owner.attempt_id,
        owner_epoch=owner.owner_epoch, worker_id=owner.worker_id, returned_event_offset=returned_event_offset,
        events=references)
    material = RuntimeEventCompletion(**value, completion_sha256=approval_value_hash(value))
    _require_producer(cur, settings, binding, material)
    # Inherit the last original event's declared source: legacy graph-log
    # boundary or versioned native checkpoint creation, never application commit.
    # Repeat calls reuse that exact intent without upgrading historical records.
    return _declaration(binding, material, event_log[-1]["timestamp"])


def _declaration(binding, material, timestamp):
    return ExecutionEvent(id=completion_event_id(binding), session_id=binding.session_id, type=EVENT_TYPE,
        timestamp=timestamp, payload={"turn_id": binding.turn_id, "phase": "runtime",
            "message": "Runtime graph event collection persisted; application finalization remains separate.",
            "completion": material.model_dump(mode="json")})


def read_completion(cur, settings, binding, native_terminal):
    """Read-only material verification; the caller separately verifies native state.

    This is not recovery admission. No new graph, result asset, timestamps,
    events, task receipts or execution rights are created by reading it.
    """
    terminal = _require_terminal(binding, native_terminal)
    rows = _event_rows(cur, settings, binding.session_id, [completion_event_id(binding)])
    row = rows.get(completion_event_id(binding))
    _require(row is not None and row["type"] == EVENT_TYPE
        and row["payload"].get("turn_id") == binding.turn_id, "Original Runtime event completion is missing")
    try:
        material = RuntimeEventCompletion.model_validate(row["payload"].get("completion"))
    except ValueError as exc:
        raise FrameworkMessageStageRecoveryRequired("Original Runtime event completion is invalid") from exc
    _require(material.binding_fingerprint == binding.fingerprint and material.native_terminal == terminal,
        "Runtime event completion differs from the exact native terminal")
    _require_producer(cur, settings, binding, material)
    event_log = _read_event_references(cur, settings, binding, material.events, before_sequence=row["event_sequence"])
    _require_log(binding, event_log, material.returned_event_offset)
    _require_event_intent(row, _declaration(binding, material, event_log[-1]["timestamp"]))
    return RuntimeEventCompletionRead(completion=material, event_log=event_log)


def _read_event_references(cur, settings, binding, references, *, before_sequence=None):
    originals = _event_rows(cur, settings, binding.session_id, [item.event_id for item in references])
    event_log = []
    for reference in references:
        original = originals.get(reference.event_id)
        _require(original is not None and _event_row_hash(original) == reference.row_sha256
            and original["event_sequence"] == reference.event_sequence
            and (before_sequence is None or original["event_sequence"] < before_sequence),
            "Original Runtime event row changed or disappeared")
        payload = dict(original["payload"] or {})
        payload.pop("_harness_context", None)
        intent = dict(id=reference.event_id, timestamp=reference.timestamp, type=original["type"], payload=payload)
        _require(approval_value_hash(intent) == reference.intent_sha256, "Original Runtime event intent changed")
        _require_event_intent(original, ExecutionEvent(session_id=binding.session_id, **intent))
        event_log.append(intent)
    return event_log


def _pause_projection_producers(cur, settings, source, prefix, root_pending, rows):
    """Map only post-admission pause ACKs to their actual expired writers."""
    from src.application.runtime.turn_projection import PAUSE_EVENT_TYPES
    from src.runtime.framework_message_recovery import _expired
    from src.runtime.framework_message_stages import message_stage_table, validate_message_stage

    binding = source.binding
    cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE binding_id=%s FOR SHARE",
        (binding.binding_id,))
    record = cur.fetchone()
    _require(record is not None, "Child pause projection has no original message stage")
    stage = validate_message_stage(record["record"])
    producers = {}
    for index, link in enumerate(stage.recoveries):
        if link.pending_sha256_version != 8:
            continue
        following = stage.recoveries[index + 1] if index + 1 < len(stage.recoveries) else None
        _require(following is None or following.pending_sha256_version == 8,
            "Child pause projection has a foreign continuation")
        start = len(link.native_event_references) - len(prefix.events)
        end = len(following.native_event_references) - len(prefix.events) if following else len(rows)
        _require(link.pending_source == source and link.native_pending_proof == root_pending.proof.model_dump(mode="json")
            and 0 < start <= end <= len(rows), "Child pause projection has no matching admitted event boundary")
        admission = _event_admission_sequence(cur, settings, binding, link)
        _require(rows[start - 1]["event_sequence"] < admission,
            "Child pause projection precedes its admitted event boundary")
        if start == end:
            continue
        attempt, epoch = ((following.predecessor_attempt_id, following.predecessor_owner_epoch)
            if following else (stage.owner_attempt_id, stage.owner_epoch))
        cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s FOR SHARE",
            (link.task_id,))
        task = cur.fetchone()
        _require(task is not None and _expired(task) and task["operation"] == "message_recover"
            and task["attempt_id"] == attempt and task["reference_id"] == source.task_id
            and task["parent_task_id"] == link.predecessor_task_id and task["pause_requested"]
            and epoch > link.predecessor_owner_epoch, "Child pause projection has no expired admitted writer")
        writer = original_checkpoint_source(cur, settings, binding, task, epoch)
        claim = _producer_claim_sequence(cur, settings, binding, writer)
        _require(admission < claim < rows[start]["event_sequence"],
            "Child pause projection is outside its producer claim")
        for row in rows[start:end]:
            _require(row["type"] in PAUSE_EVENT_TYPES, "Child pause writer cannot add native callbacks")
            producers[row["id"]] = writer
    return producers


def read_paused_subagent_event_tail(cur, settings, source, prefix, root_pending, child_pending, *,
                                   prefix_event_log, preparation):
    """Authenticate task lifecycle ACKs and any following child pause projection prefix.

    No upstream counterpart (checked: read_pending_tool_event_tail, pinned
    BaseTool.arun callbacks, v4 §10.1): an interrupted task writes no new root
    checkpoint after its awaited paused callback. Read original rows only.
    """
    from src.application.deep_agents.native_pending import validate_native_subagent_callback_position
    from src.application.deep_agents.native_pause import subagent_pause_position
    from src.application.runtime.turn_projection import (
        PAUSE_EVENT_TYPES, deep_agent_pause_event_specs, project_deep_agent_checkpoint_callback_facts,
    )
    from src.infrastructure.storage_utils import ensure_utc_datetime
    from src.runtime.execution_logging import build_graph_event_intent, subagent_event_details
    from src.schemas.framework_graph_input import (
        FRAMEWORK_SUBAGENT_PAUSE_KEY, FrameworkTerminalEventPreparation, TERMINAL_EVENT_PREPARATION_KEY,
    )

    binding = source.binding
    rules = FrameworkTerminalEventPreparation.model_validate(
        preparation.runtime_preparation.initial_state["context_bundle"].get(TERMINAL_EVENT_PREPARATION_KEY))
    cur.execute(f"SELECT id,session_id,type,timestamp,payload,event_sequence FROM "
        f"{settings.database.postgres_event_table} WHERE session_id=%s AND payload->>'turn_id'=%s "
        "AND (payload ? 'step' OR type=ANY(%s)) AND event_sequence>%s ORDER BY event_sequence FOR SHARE",
        (binding.session_id, binding.turn_id, list(PAUSE_EVENT_TYPES), prefix.events[-1].event_sequence))
    rows = [dict(row) for row in cur.fetchall()]
    events, references = [], []
    previous_sequence = prefix.events[-1].event_sequence
    pause_specs = None
    pause_count = 0
    producers = (_pause_projection_producers(cur, settings, source, prefix, root_pending, rows)
        if any(row["type"] in PAUSE_EVENT_TYPES for row in rows) else {})
    for row in rows:
        payload = dict(row["payload"] or {})
        context = payload.pop("_harness_context", {})
        callback = payload.get("subagent_event")
        # Original SDK callbacks can lack optional enrichment. A recovery
        # writer, however, must be identified explicitly by its own claim.
        producer = producers.get(row["id"], source)
        _require(isinstance(context, dict)
            and context.get("attempt_id", source.attempt_id) == producer.attempt_id
            and context.get("worker_id", source.worker_id) == producer.worker_id
            and row["event_sequence"] > previous_sequence,
            "Paused subagent callback tail contains unrelated events or a foreign producer")
        timestamp = ensure_utc_datetime(row["timestamp"])
        _require(timestamp is not None, "Paused subagent callback has no original timestamp")
        if row["type"] in PAUSE_EVENT_TYPES:
            if pause_specs is None:
                _require(FRAMEWORK_SUBAGENT_PAUSE_KEY in preparation.feature_flags
                    and events and events[-1]["type"] == "graph.subagent_paused",
                    "Pause projection has no original paused child callback")
                pause = subagent_pause_position(binding, root_pending, child_pending)
                _require(pause.matches_subagent_topology(preparation, preparation.required_message_stage_version),
                    "Pause projection differs from its original child topology")
                pause_specs = deep_agent_pause_event_specs(pause.model_dump(mode="json"),
                    loop_iteration=preparation.runtime_preparation.initial_state["loop_iteration"])
            _require(pause_count < len(pause_specs), "Paused child projection contains duplicate acknowledgements")
            name, phase, message, details = pause_specs[pause_count]
            pause_count += 1
        else:
            _require(not pause_count and row["type"] in {"graph.subagent_started", "graph.subagent_paused"}
                and isinstance(callback, dict)
                and callback.get("checkpoint_namespace") == child_pending.checkpoint_namespace,
                "Paused subagent callback tail contains unrelated events or a foreign producer")
            name, phase, message, details = subagent_event_details(callback, pilot_stage=rules.pilot_stage)
        state = {"session_id": binding.session_id, "turn_id": binding.turn_id,
            "trace_id": preparation.trace_id, "event_log": [*prefix_event_log, *events]}
        expected = build_graph_event_intent(state, name, phase, message,
            event_id=row["id"], timestamp=timestamp, **details)
        _require(row["type"] == name and approval_value_hash(payload) == approval_value_hash(expected.payload),
            "Paused subagent callback tail differs from its original lifecycle envelope")
        intent = dict(id=row["id"], timestamp=timestamp.isoformat(), type=row["type"], payload=payload)
        _require_event_intent(row, ExecutionEvent(session_id=binding.session_id, **intent))
        events.append(intent)
        references.append(RuntimeEventReference(event_id=intent["id"], timestamp=intent["timestamp"],
            event_sequence=row["event_sequence"], intent_sha256=approval_value_hash(intent),
            row_sha256=_event_row_hash(row)))
        previous_sequence = row["event_sequence"]
    combined = [*prefix_event_log, *events]
    _require_ordered_log(binding, combined, prefix.returned_event_offset)
    facts = project_deep_agent_checkpoint_callback_facts(preparation.runtime_preparation,
        event_log=combined, returned_event_offset=prefix.returned_event_offset)
    callbacks = tuple(item for item in facts.subagent_events
        if item.get("checkpoint_namespace") == child_pending.checkpoint_namespace)
    validate_native_subagent_callback_position(binding, root_pending, child_pending, callbacks)
    logger.info("framework_paused_subagent_event_tail_read", extra={
        "binding_id": binding.binding_id, "task_id": source.task_id,
        "checkpoint_id": prefix.checkpoint_id, "tail_event_count": len(events), "pause_event_count": pause_count,
        "recovered_pause_event_count": len(producers),
        "checkpoint_namespace": child_pending.checkpoint_namespace})
    return events, tuple(references)


def read_pending_tool_event_tail(cur, settings, binding, prefix, native, jobs, *, prefix_event_log):
    """Read only the callback suffix proven by already returned native tools.

    A checkpoint prefix can predate the durable application callback for a
    successful sibling task. Reuse the saved native ToolMessage and its
    original projection to identify that one callback; reject missing,
    duplicate, reordered, foreign, or unrelated turn events. This remains a
    source read and grants no continuation or execution authority.
    """
    from langchain_core.messages import AIMessage, ToolMessage

    from src.schemas.framework_tool_projection import TOOL_PROJECTION_KEY, parse_tool_projection
    from src.schemas.framework_native_task import FrameworkNativeToolTask, NATIVE_TASK_KEY
    from src.schemas.framework_approval import framework_tool_call_id
    from src.infrastructure.storage_utils import ensure_utc_datetime
    from src.runtime.execution_logging import governed_tool_event_payload, governed_tool_event_type

    by_job = {item.id: item for item in jobs}
    messages = native.snapshot.values.get("messages", [])
    _require(isinstance(messages, list), "Ordinary pending native messages are unavailable for callback recovery")
    pending_tasks = {task.id for task in native.snapshot.tasks}
    pending_source_message = next((message for message in reversed(messages) if isinstance(message, AIMessage)), None)
    _require(native.snapshot.next == ("tools",) and pending_tasks
        and pending_source_message is not None and pending_source_message.id,
        "Ordinary pending callback tail has no exact current tools batch")
    materials = []
    for message in messages:
        if (not isinstance(message, ToolMessage) or not isinstance(message.artifact, dict)
            or TOOL_PROJECTION_KEY not in message.artifact):
            continue
        material = parse_tool_projection(message.artifact[TOOL_PROJECTION_KEY])
        if material.binding_fingerprint != binding.fingerprint:
            continue
        record = material.record
        _require(record.approval_id is None,
            "Ordinary pending callback tail cannot import approval projection material")
        if record.job_id is None:
            _require(record.status in {"denied", "failed"} and record.started_at is None
                and record.completed_at is None,
                "Ordinary pending callback without a ToolJob is not a pre-execution refusal")
        else:
            _require(record.job_id in by_job,
                "Ordinary pending callback has no original ToolJob")
        ordinal = material.message.metadata.get("ordinal")
        _require(type(ordinal) is int and ordinal >= 1,
            "Ordinary pending callback has no original application ordinal")
        materials.append(material)
    materials.sort(key=lambda item: item.message.metadata["ordinal"])
    _require(len({item.record.call_id for item in materials}) == len(materials)
        and len({item.record.job_id for item in materials if item.record.job_id is not None})
            == len([item for item in materials if item.record.job_id is not None]),
        "Ordinary pending callback materials have duplicate source identities")

    expected = []

    def add_expected(kind, *, call_id, tool_key, trace_id, record=None):
        expected.append({"type": kind, "call_id": call_id,
            "job_id": record.job_id if record is not None else None,
            "tool_key": tool_key, "trace_id": trace_id or "", "record": record})

    # The event stream records each governed call before invoking its handler,
    # including a sibling that later became the pending task. These requests
    # are sourced from the immutable native-task/job identity, not guessed from
    # event rows.
    for job in jobs:
        try:
            position = FrameworkNativeToolTask.model_validate(job.metadata.get(NATIVE_TASK_KEY))
        except ValueError as exc:
            raise FrameworkMessageStageRecoveryRequired(
                "Ordinary pending ToolJob has no supported event request identity") from exc
        _require(position.binding_fingerprint == binding.fingerprint
            and position.thread_id == binding.thread_id and position.checkpoint_namespace == ""
            and position.tool_name == job.tool_key and framework_tool_call_id(binding, position) == job.call_id,
            "Ordinary pending request event differs from its original native ToolJob")
        if position.graph_task_id not in pending_tasks:
            continue
        add_expected("tool.execution_requested", call_id=job.call_id, tool_key=job.tool_key,
            trace_id=job.trace_id)

    for material in materials:
        # Previous batches can have legitimate replay callbacks inside the
        # authenticated ACK prefix. They are complete history, not outstanding
        # callbacks of this native tools batch. The material reader still
        # checks every historical ToolMessage against its original Job.
        if material.source.source_message_id != pending_source_message.id:
            continue
        record = material.record
        if record.job_id is None:
            source = material.source
            _require(framework_tool_call_id(binding, source) == record.call_id,
                "Ordinary pending refusal request differs from its original native call")
            add_expected("tool.execution_requested", call_id=record.call_id, tool_key=record.tool_key,
                trace_id=record.trace_id)
        event_kind = governed_tool_event_type(record.status)
        add_expected(event_kind, call_id=record.call_id, tool_key=record.tool_key,
            trace_id=record.trace_id, record=record)

    def identity_matches(item, expected_event):
        return (item["type"] == expected_event["type"]
            and item["payload"].get("call_id") == expected_event["call_id"]
            and (expected_event["type"] == "tool.execution_requested"
                or item["payload"].get("tool_job_id") == expected_event["job_id"]))

    def full_payload(expected_event, state, replayed=None):
        return governed_tool_event_payload(state, expected_event["type"], binding.runtime_kind,
            tool_key=expected_event["tool_key"], call_id=expected_event["call_id"],
            record=expected_event["record"], replayed=replayed)

    remaining = list(expected)
    seen_requests = set()
    for item in prefix_event_log:
        matches = [candidate for candidate in expected if identity_matches(item, candidate)]
        if not matches:
            continue
        _require(len(matches) == 1, "Ordinary pending prefix ambiguously matches original tool events")
        candidate = matches[0]
        _require(candidate in remaining, "Ordinary pending callback is duplicated in its checkpoint prefix")
        replayed = item["payload"].get("replayed") if candidate["record"] is not None else None
        if candidate["record"] is not None:
            _require(type(replayed) is bool,
                "Ordinary pending prefix tool completion has no original replay marker")
        step = item["payload"].get("step")
        _require(type(step) is int, "Ordinary pending prefix tool event has no original step")
        state = {"session_id": binding.session_id, "turn_id": binding.turn_id,
            "trace_id": candidate["trace_id"], "event_log": prefix_event_log[:step - 1]}
        _require(item["payload"] == full_payload(candidate, state, replayed),
            "Ordinary pending event in its checkpoint prefix differs from the original tool call")
        if candidate["type"] == "tool.execution_requested":
            seen_requests.add(candidate["call_id"])
        else:
            _require(candidate["call_id"] in seen_requests,
                "Ordinary pending prefix tool result has no preceding original request")
        remaining.remove(candidate)

    last_sequence = prefix.events[-1].event_sequence
    last_step = prefix_event_log[-1]["payload"].get("step")
    _require(type(last_step) is int, "Ordinary pending callback prefix has no original event step")
    cur.execute(f"SELECT id,session_id,type,timestamp,payload,event_sequence FROM "
        f"{settings.database.postgres_event_table} WHERE session_id=%s AND payload->>'turn_id'=%s "
        "AND payload ? 'step' AND event_sequence>%s ORDER BY event_sequence FOR SHARE",
        (binding.session_id, binding.turn_id, last_sequence))
    rows = [dict(row) for row in cur.fetchall()]
    if len(rows) != len(remaining):
        logger.warning("framework_pending_tool_event_tail_count_mismatch", extra={
            "binding_id": binding.binding_id, "checkpoint_id": prefix.checkpoint_id,
            "expected_events": len(remaining), "observed_turn_events": len(rows),
            "observed_event_types": [row["type"] for row in rows],
            "observed_steps": [(row["payload"] or {}).get("step") for row in rows]})
    _require(len(rows) == len(remaining),
        f"Ordinary pending callback tail has missing or unrelated original events "
        f"(expected={len(remaining)}, observed={len(rows)}, "
        f"types={[row['type'] for row in rows]})")

    event_log, references = [], []
    previous_sequence = last_sequence
    for index, row in enumerate(rows, start=1):
        step = last_step + index
        payload = dict(row["payload"] or {})
        payload.pop("_harness_context", None)
        matches = [candidate for candidate in remaining if candidate["type"] == row["type"]
            and candidate["call_id"] == payload.get("call_id")
            and (candidate["type"] == "tool.execution_requested"
                or candidate["job_id"] == payload.get("tool_job_id"))]
        _require(len(matches) == 1,
            "Ordinary pending callback tail has an unknown or duplicate original event")
        candidate = matches[0]
        replayed = payload.get("replayed") if candidate["record"] is not None else None
        if candidate["record"] is not None:
            _require(type(replayed) is bool,
                "Ordinary pending callback has no original replay marker")
        state = {"session_id": binding.session_id, "turn_id": binding.turn_id,
            "trace_id": candidate["trace_id"], "event_log": prefix_event_log + event_log}
        _require(payload == full_payload(candidate, state, replayed)
            and row["event_sequence"] > previous_sequence,
            "Ordinary pending callback tail differs from its original native result or order")
        if candidate["type"] == "tool.execution_requested":
            seen_requests.add(candidate["call_id"])
        else:
            _require(candidate["call_id"] in seen_requests,
                "Ordinary pending tool result has no preceding original request")
        remaining.remove(candidate)
        timestamp = ensure_utc_datetime(row["timestamp"])
        _require(timestamp is not None, "Ordinary pending callback has no original timestamp")
        intent = dict(id=row["id"], timestamp=timestamp.isoformat(), type=row["type"], payload=payload)
        _require_event_intent(row, ExecutionEvent(session_id=binding.session_id, **intent))
        reference = RuntimeEventReference(event_id=intent["id"], timestamp=intent["timestamp"],
            event_sequence=row["event_sequence"], intent_sha256=approval_value_hash(intent),
            row_sha256=_event_row_hash(row))
        event_log.append(intent)
        references.append(reference)
        previous_sequence = row["event_sequence"]

    _require_ordered_log(binding, prefix_event_log + event_log, prefix.returned_event_offset)
    logger.info("framework_pending_tool_event_tail_read", extra={"binding_id": binding.binding_id,
        "checkpoint_id": prefix.checkpoint_id, "tail_events": len(event_log),
        "expected_tool_events": len(expected)})
    return event_log, tuple(references)
