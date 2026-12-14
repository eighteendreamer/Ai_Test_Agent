"""Shared tool originals, including authenticated applied approvals, not authority."""
from __future__ import annotations

from dataclasses import dataclass
import logging

from langchain_core.messages import AIMessage, ToolMessage

from src.application.deep_agents.framework_transcript import deserialize_messages
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.schemas.framework_approval import approval_value_hash
from src.schemas.framework_tool_projection import (
    FrameworkToolProjection, FrameworkRuntimeToolProjection, TOOL_PROJECTION_KEY, parse_tool_projection,
)


logger = logging.getLogger(__name__)


def _require(condition, message):
    if not condition:
        raise FrameworkMessageStageRecoveryRequired(message)


@dataclass(frozen=True)
class _ExternalArtifact:
    tool_job_id: str
    artifact_id: str
    uri: str
    sha256: str


def _require_artifacts_match_job_output(job, artifacts, *, collect_external=False):
    """Bind each stored artifact row to its original ToolJob output descriptor."""
    raw_artifacts = job.output_payload.get("artifacts", [])
    if not isinstance(raw_artifacts, list):
        logger.warning("framework_tool_original_artifact_rejected", extra={
            "tool_job_id": job.id, "reason": "descriptor_list_unsupported"})
    _require(isinstance(raw_artifacts, list), "Controlled original ToolJob artifacts are unsupported")
    descriptors = []
    for item in raw_artifacts:
        if not isinstance(item, dict):
            logger.warning("framework_tool_original_artifact_rejected", extra={
                "tool_job_id": job.id, "reason": "descriptor_unsupported"})
        _require(isinstance(item, dict), "Controlled original ToolJob artifact descriptor is unsupported")
        path = str(item.get("path") or "").strip()
        content = str(item.get("content") or "")
        if not path and not content:
            continue
        public_metadata = {key: value for key, value in item.items()
            if key not in {"type", "label", "path", "content"} and not str(key).startswith("__")}
        descriptors.append({"artifact_type": str(item.get("type") or "file"),
            "label": item.get("label"), "path": path or "inline://artifact",
            "content": content, "metadata": public_metadata})
    if len(descriptors) != len(artifacts):
        logger.warning("framework_tool_original_artifact_rejected", extra={
            "tool_job_id": job.id, "reason": "descriptor_count_mismatch",
            "descriptor_count": len(descriptors), "stored_count": len(artifacts)})
    _require(len(descriptors) == len(artifacts),
        "Controlled original ToolArtifact rows differ from their ToolJob output descriptors")

    unmatched = list(descriptors)
    external_object_materials = []
    for artifact in artifacts:
        stored_metadata = {key: value for key, value in artifact.metadata.items()
            if not str(key).startswith("__")}
        match_index = next((index for index, item in enumerate(unmatched)
            if item["artifact_type"] == artifact.artifact_type
            and item["label"] == artifact.label
            and item["path"] == artifact.path
            and approval_value_hash(item["metadata"]) == approval_value_hash(stored_metadata)
            and (not item["content"] or (artifact.metadata.get("__storage_mode") == "inline_text"
                and artifact.metadata.get("__content_text") == item["content"]))), None)
        if match_index is None:
            logger.warning("framework_tool_original_artifact_rejected", extra={
                "tool_job_id": job.id, "artifact_id": artifact.id, "reason": "descriptor_mismatch"})
        _require(match_index is not None,
            "Controlled original ToolArtifact identity, metadata, or inline content differs from its ToolJob output")
        descriptor = unmatched[match_index]
        if collect_external and artifact.path.startswith("rustfs://"):
            expected_sha256 = descriptor["metadata"].get("sha256")
            if (not isinstance(expected_sha256, str) or len(expected_sha256) != 64
                or any(character not in "0123456789abcdef" for character in expected_sha256)):
                logger.warning("framework_tool_original_artifact_rejected", extra={
                    "tool_job_id": job.id, "artifact_id": artifact.id,
                    "reason": "external_object_digest_missing"})
                _require(False, "Controlled original RustFS ToolArtifact has no supported content digest")
            external_object_materials.append(_ExternalArtifact(job.id, artifact.id, artifact.path, expected_sha256))
        unmatched.pop(match_index)
    _require(not unmatched, "Controlled original ToolJob has an artifact without a stored ToolArtifact row")
    return external_object_materials


def _verify_external_artifacts(settings, references):
    """Hash only references matched to both the Job and its stored artifact rows."""
    if not references:
        return []
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService

    object_storage = ArtifactStorageService(settings)
    external_object_materials = []
    try:
        for artifact in references:
            try:
                actual_sha256 = object_storage.read_object_sha256_sync(artifact.uri)
            except Exception as exc:
                logger.warning("framework_tool_original_artifact_rejected", extra={
                    "tool_job_id": artifact.tool_job_id, "artifact_id": artifact.artifact_id,
                    "reason": "external_object_unreadable", "error_type": type(exc).__name__})
                raise FrameworkMessageStageRecoveryRequired(
                    "Controlled original RustFS ToolArtifact bytes could not be verified") from exc
            if actual_sha256 != artifact.sha256:
                logger.warning("framework_tool_original_artifact_rejected", extra={
                    "tool_job_id": artifact.tool_job_id, "artifact_id": artifact.artifact_id,
                    "reason": "external_object_digest_mismatch"})
            _require(actual_sha256 == artifact.sha256,
                "Controlled original RustFS ToolArtifact bytes differ from their frozen digest")
            external_object_materials.append({"tool_job_id": artifact.tool_job_id, "artifact_id": artifact.artifact_id,
                "sha256": actual_sha256})
    finally:
        object_storage.close_sync()
    return external_object_materials


def _read_job_materials(cur, settings, jobs, *, include_artifact_digest, collect_external):
    from src.application.runtime.tool_runtime_service import ToolRuntimeService
    from src.runtime.postgres_tool_job_store import _artifact_from_row

    outputs, artifact_materials, references = {}, [], []
    for job in jobs:
        cur.execute(f"SELECT * FROM {settings.database.postgres_tool_artifact_table} WHERE tool_job_id=%s "
            "ORDER BY created_at ASC FOR SHARE", (job.id,))
        artifacts = [_artifact_from_row(row) for row in cur.fetchall()]
        _require(len(artifacts) == job.artifact_count and all((a.session_id, a.turn_id, a.tool_key)
            == (job.session_id, job.turn_id, job.tool_key) for a in artifacts),
            "Controlled original artifacts differ from their ToolJob")
        if include_artifact_digest:
            references.extend(_require_artifacts_match_job_output(job, artifacts, collect_external=collect_external))
            artifact_materials.append({"tool_job_id": job.id, "artifacts": [
                artifact.model_dump(mode="json") for artifact in sorted(artifacts, key=lambda item: item.id)]})
        outputs[job.id] = ToolRuntimeService.project_record_output(tool_key=job.tool_key,
            result=job.output_payload, session_id=job.session_id, artifacts=artifacts, metadata=job.metadata)
    return outputs, artifact_materials, tuple(references)


def read_projected_job_outputs(cur, settings, jobs, *, include_artifact_digest=False,
                               verify_external_objects=False):
    """Original artifacts and the existing enrichment rule on this connection."""
    outputs, artifact_materials, references = _read_job_materials(cur, settings, jobs,
        include_artifact_digest=include_artifact_digest, collect_external=verify_external_objects)
    if include_artifact_digest:
        external_object_materials = _verify_external_artifacts(settings, references)
        return (outputs, approval_value_hash(artifact_materials),
            approval_value_hash(sorted(external_object_materials,
                key=lambda item: (item["tool_job_id"], item["artifact_id"]))))
    return outputs


def read_invocation_tool_materials(cur, settings, owner, manifest, asset, *, continuation, verified_tools):
    """Return references for unlocked verification before releasing settled slots to the graph."""
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    pending = invocation_objects_to_verify(cur, settings, owner.binding,
        asset.runtime_preparation.initial_state, verified_tools)
    if pending is not None:
        return pending
    # JSONB preserves the record, not the order used to render its download
    # descriptors. Only the original Turn selects the material format.
    if manifest["graph_input_asset"]["feature_flags"].get("tool_projection_version") not in {2, 3}:
        return ()
    records = [row for row in asset.runtime_preparation.initial_state["tool_results"]
        if row.get("approval_id") is not None and row["status"] != "waiting_approval"]
    _require(not records or continuation is not None, "Settled approvals require the original projection reader")
    applied = read_prepared_approval_materials(cur, owner.binding, manifest.get("approval_graph_inputs", {}),
        records, continuation=continuation)
    source = RuntimeCheckpointSource.model_validate(owner.model_dump(exclude={"owner_token"}))
    ordinary = read_prepared_ordinary_materials(cur, settings, source, asset)
    return (*applied.values(), *ordinary)


def _original_tool_messages(cur, settings, source, asset, checkpoint_id):
    from src.application.runtime.framework_native_schema import native_source_graph

    binding = source.binding
    _require(asset.runtime_preparation.identity.binding == binding,
        "Prepared ordinary tools differ from their original binding")
    location = {"thread_id": binding.thread_id}
    if checkpoint_id is not None:
        location["checkpoint_id"] = checkpoint_id
    with native_source_graph(cur, settings, source, asset) as (graph, _):
        snapshot = graph.get_state({"configurable": location})
    _require(snapshot.config is not None and (checkpoint_id is None
        or snapshot.config["configurable"].get("checkpoint_id") == checkpoint_id),
        "Prepared ordinary tool has no matching original checkpoint")
    return snapshot.values.get("messages", [])


def read_prepared_ordinary_materials(cur, settings, source, asset, *, checkpoint_id=None):
    """Bind earlier non-approval slots to native messages and their original jobs."""
    from src.runtime.postgres_tool_job_store import _job_from_row
    from src.schemas.tool_runtime import ToolExecutionRecord

    initial = asset.runtime_preparation.initial_state
    records = initial["tool_results"]
    slots = {index: ToolExecutionRecord.model_validate(row) for index, row in enumerate(records, start=1)
        if row.get("approval_id") is None}
    if not slots:
        return ()
    binding = source.binding
    messages = _original_tool_messages(cur, settings, source, asset, checkpoint_id)
    job_ids = [record.job_id for record in slots.values() if record.job_id is not None]
    cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} "
        "WHERE id=ANY(%s) AND session_id=%s AND turn_id=%s ORDER BY id FOR SHARE",
        (job_ids, binding.session_id, binding.turn_id))
    jobs = [_job_from_row(row) for row in cur.fetchall()]
    _require(len(jobs) == len(job_ids), "Prepared ordinary tool has no matching original job")
    return read_ordinary_slot_materials(cur, settings, asset, binding, messages, jobs, slots, initial["event_log"])


@dataclass(frozen=True)
class OriginalToolInputs:
    jobs: tuple
    applied: tuple
    outputs: dict
    artifact_digest: str
    external_artifacts: tuple[_ExternalArtifact, ...]

    def verify_objects(self, settings):
        # Do not hold the Session or Task locks while streaming object bytes.
        # The next transaction rechecks this exact input including references.
        _verify_external_artifacts(settings, self.external_artifacts)

    def pending_verification(self, verified_tools):
        if verified_tools is not None:
            _require(self == verified_tools, "Original tool materials changed during object verification")
            return None
        return self if self.external_artifacts else None


def read_original_tool_inputs(cur, settings, jobs, applied=()):
    outputs, artifacts, references = _read_job_materials(cur, settings, jobs,
        include_artifact_digest=True, collect_external=True)
    return OriginalToolInputs(tuple(jobs), tuple(applied), outputs, approval_value_hash(artifacts), references)


def read_turn_tool_inputs(cur, settings, binding):
    from src.runtime.postgres_tool_job_store import _job_from_row

    cur.execute(f"SELECT * FROM {settings.database.postgres_tool_job_table} "
        "WHERE session_id=%s AND turn_id=%s ORDER BY id FOR SHARE", (binding.session_id, binding.turn_id))
    return read_original_tool_inputs(cur, settings, [_job_from_row(row) for row in cur.fetchall()])


def verify_turn_tool_objects(settings, binding):
    """Read only durable references, release locks for I/O, then let the caller recheck the inputs."""
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction, lock_owner_row

    with postgres_connect(settings) as connection, connection.cursor() as cur:
        configure_runtime_owner_transaction(cur, settings)
        lock_owner_row(cur, settings, binding)
        inputs = read_turn_tool_inputs(cur, settings, binding)
    inputs.verify_objects(settings)
    return inputs


def invocation_objects_to_verify(cur, settings, binding, state, verified_tools):
    """Call after receipt checks and before the first write in a continuation transaction."""
    # Historical tool-free pauses need no ToolJob store. A jobless refusal
    # likewise has no object, and still needs its native and audit evidence.
    if not any(row.get("job_id") for row in state.get("tool_results", [])):
        _require(verified_tools is None, "Tool references disappeared during object verification")
        return None
    return read_turn_tool_inputs(cur, settings, binding).pending_verification(verified_tools)


def with_verified_tool_objects(settings, transaction, *args):
    """A receipt or tool-free grant needs one transaction. External I/O requires a second locked check."""
    result = transaction(*args, verified_tools=None)
    if not isinstance(result, OriginalToolInputs):
        return result
    result.verify_objects(settings)
    return transaction(*args, verified_tools=result)


def read_terminal_tool_inputs(cur, settings, source, asset, jobs, applied, sealed):
    """Lock business originals. A refusal may have no Job at all."""
    from src.application.deep_agents.native_terminal import read_native_terminal_original

    approved_ids = {item.record.job_id for item in applied}
    ordinary = any(job.id not in approved_ids for job in jobs)
    inputs = read_original_tool_inputs(cur, settings, jobs, applied)
    # Unsealed admission already verifies this exact state with its ACK prefix.
    if sealed is not None and (ordinary or _refusal_events(sealed.event_log)):
        read_native_terminal_original(cur, settings, source, sealed.completion.native_terminal, asset)
    return inputs


def project_terminal_tool_materials(asset, binding, native, events, inputs):
    """Only the verified completion or checkpoint prefix can authenticate jobless slots."""
    from src.schemas.tool_runtime import ToolExecutionRecord

    rows = asset.runtime_preparation.initial_state["tool_results"]
    ordered = read_unapproved_tool_materials(asset, binding, native.values.get("messages", []), inputs.jobs,
        applied_materials=inputs.applied, event_log=events,
        projected_outputs=inputs.outputs, verify_ordinary_sources=True)
    _require(len(ordered) >= len(rows) and all(
        item.record.call_id == row["call_id"] and (item.record == ToolExecutionRecord.model_validate(row)
            if row.get("approval_id") is None else item.record.approval_id == row["approval_id"])
        for row, item in zip(rows, ordered)), "Terminal tools differ from their original prepared prefix")
    return ordered


def read_ordinary_slot_materials(cur, settings, asset, binding, messages, jobs, slots, event_log):
    """Use the caller's verified native snapshot and locked business jobs."""
    # Download links alone do not authenticate the inline bytes behind them.
    outputs, _, _ = read_projected_job_outputs(cur, settings, jobs, include_artifact_digest=True)
    return read_unapproved_tool_materials(asset, binding, messages, jobs,
        event_log=event_log, projected_outputs=outputs, ordinary_slots=slots)


def read_prepared_approval_materials(cur, binding, preparations, records, *, continuation, pending_approval_id=None):
    """Authenticate frozen application slots through the original applied receipts."""
    from src.schemas.tool_runtime import ToolExecutionRecord
    from src.schemas.session import ToolApprovalRequest
    from src.application.runtime.tool_messages import waiting_tool_record

    materials = {}
    for record in records:
        candidates = [raw["task_id"] for raw in preparations.values()
            if raw["approval_id"] == record.get("approval_id")]
        _require(bool(candidates), "Approval result original tool preparation is missing")
        for candidate in candidates:
            original = continuation.read_applied_tool_projection_in_transaction(cur, binding, candidate)
            frozen = ToolExecutionRecord.model_validate(record)
            expected = original.record
            if frozen.status == "waiting_approval" and frozen.approval_id == pending_approval_id:
                # This invocation froze its own pending slot before execution.
                # Authenticate the entire waiting projection using the same rule
                # as normal delivery; applied siblings still compare terminal
                # records in full. Only the applied receipt supplies the result.
                cur.execute(f"SELECT * FROM {continuation._settings.database.postgres_approval_table} WHERE id=%s FOR SHARE",
                    (pending_approval_id,))
                approval = ToolApprovalRequest.model_validate(cur.fetchone())
                job = continuation._jobs.get_job_in_transaction(cur, original.record.job_id, for_update=True)
                _require(job is not None, "Approval result original tool materials conflict with their prepared slots")
                expected = waiting_tool_record(approval, job)
            valid = (expected == frozen
                and (record["call_id"] not in materials or materials[record["call_id"]] == original))
            if not valid:
                logger.warning("framework_approval_prepared_slot_rejected", extra={
                    "binding_id": binding.binding_id, "approval_id": frozen.approval_id,
                    "tool_job_id": frozen.job_id, "status": frozen.status,
                    "pending_approval_id": pending_approval_id})
            _require(valid, "Approval result original tool materials conflict with their prepared slots")
            materials[record["call_id"]] = original
    _require(len(materials) == len(records), "Approval result has conflicting original prepared tool slots")
    return materials


def _require_ordinary_source(binding, source, material, job, *, original):
    from src.application.deep_agents.native_interrupts import _source_call
    from src.schemas.framework_native_task import FrameworkNativeToolTask, NATIVE_TASK_KEY

    identity = material.source
    try:
        _source_call([source], identity.tool_call_id, identity.tool_name, identity.arguments)
        if job is not None:
            # Pre-position Jobs were readable only as already settled, plain
            # message results. No pending continuation or mixed approval can
            # acquire a task identity from this historical display contract.
            if (NATIVE_TASK_KEY not in job.metadata and not original.runtime_preparation.initial_state["tool_results"]
                and job.artifact_count == 0 and material.record.output == job.output_payload):
                logger.debug("framework_terminal_pre_position_job_read", extra={
                    "binding_id": binding.binding_id, "tool_job_id": job.id})
                return
            position = FrameworkNativeToolTask.model_validate(job.metadata.get(NATIVE_TASK_KEY))
            if position.thread_id != binding.thread_id or position.binding_fingerprint != binding.fingerprint:
                raise ValueError("Ordinary tool belongs to another native thread or binding")
            material.require_binding(binding, position)
    except ValueError as exc:
        logger.warning("framework_ordinary_tool_source_rejected", extra={
            "binding_id": binding.binding_id, "tool_job_id": material.record.job_id,
            "error_type": type(exc).__name__})
        raise FrameworkMessageStageRecoveryRequired("Prepared ordinary tool differs from its original native call") from exc


def _refusal_events(events):
    return [item for item in events if item["type"] in {"tool.execution_denied", "tool.execution_failed"}
        and item["payload"].get("tool_job_id") is None and item["payload"].get("approval_id") is None]


def require_governed_pair(binding, trace_id, events, record, *, offset):
    """Use the same complete request/settlement payloads as normal execution."""
    from src.runtime.execution_logging import governed_tool_event_payload, governed_tool_event_type

    calls = [(index, item) for index, item in enumerate(events)
        if index >= offset and item["payload"].get("call_id") == record.call_id]
    _require(record.approval_id is None and [item["type"] for _, item in calls] ==
        ["tool.execution_requested", governed_tool_event_type(record.status)],
        "Later ordinary tool has no exact original request and settlement")
    for index, item in calls:
        state = {"turn_id": binding.turn_id, "trace_id": trace_id, "event_log": events[:index]}
        settled = item["type"] != "tool.execution_requested"
        expected = governed_tool_event_payload(state, item["type"], binding.runtime_kind,
            tool_key=record.tool_key, call_id=record.call_id, record=record if settled else None,
            replayed=item["payload"].get("replayed") if settled else None)
        _require(item["payload"] == expected, "Later ordinary tool differs from its original event payload")
    return calls[-1][1]


def read_unapproved_tool_materials(original, binding, messages, jobs, *, event_log=None, projected_outputs=None,
                                  applied_materials=(), ordinary_slots=None, verify_ordinary_sources=False):
    # Application ordinals are completion order, not native task-path order.
    by_job, materials = {job.id: job for job in jobs}, {}
    # The caller authenticates prior records through the original approval
    # receipts or ordinary slots. Native artifacts alone are not proof.
    applied = {item.record.call_id: item for item in applied_materials}
    by_source = {(item.source.source_message_id, item.source.tool_call_id): item for item in applied_materials}
    _require(len(applied) == len(by_source) == len(applied_materials),
        "Message result has conflicting original applied tool identities")
    frozen_history = deserialize_messages(original.framework_messages)
    source = None
    for message in messages:
        if isinstance(message, AIMessage):
            source = message
        if isinstance(message, ToolMessage):
            material = by_source.get((source.id if source else None, message.tool_call_id))
            if material is not None:
                material.require_native_message(message, binding=binding, source=material.source)
                _require(isinstance(material, FrameworkRuntimeToolProjection)
                    and material.record.job_id in by_job,
                    "Message result has missing or unsupported applied tool material")
                _require(material.record.call_id not in materials or materials[material.record.call_id] == material,
                    "Message result has conflicting original tool materials")
                materials[material.record.call_id] = material
                continue
        if not isinstance(message, ToolMessage) or not isinstance(message.artifact, dict) or TOOL_PROJECTION_KEY not in message.artifact:
            continue
        material = parse_tool_projection(message.artifact[TOOL_PROJECTION_KEY])
        if material.binding_fingerprint != binding.fingerprint:
            _require(any(message == item for item in frozen_history),
                "Message result has foreign tool material outside its original frozen history")
            continue
        material = FrameworkToolProjection.from_tool_message(message, binding=binding, source=material.source)
        record = material.record
        job = by_job.get(record.job_id)
        if ordinary_slots is not None:
            # Approval results have a separate authoritative receipt reader.
            if record.approval_id is not None:
                continue
            _require(ordinary_slots.get(material.message.metadata["ordinal"]) == record,
                "Original ordinary tool differs from its prepared slot")
        if ordinary_slots is not None or verify_ordinary_sources:
            _require(source is not None and source.id == material.source.source_message_id
                and record.approval_id is None, "Original ordinary tool differs from its native source")
            _require_ordinary_source(binding, source, material, job, original=original)
        _require(isinstance(material, FrameworkRuntimeToolProjection),
            "Message result has missing or unsupported original tool material")
        if job is None and event_log is not None:
            # Pre-execution governance can refuse/fail without creating a Job.
            # This is an authenticated audit fact, never external evidence.
            _require(record.job_id is None and record.approval_id is None and record.status in {"denied", "failed"}
                and record.started_at is None and record.completed_at is None,
                "Original refused tool has no matching pre-execution governance audit fact")
            from datetime import datetime, timezone

            settled = require_governed_pair(binding, original.trace_id, event_log, record, offset=0)
            _require(settled["payload"]["replayed"] is False, "Original refused tool cannot be a replayed Job")
            timestamp = datetime.fromisoformat(settled["timestamp"])
            timestamp = timestamp.astimezone(timezone.utc).replace(tzinfo=None) if timestamp.tzinfo else timestamp
            _require(material.message.created_at == timestamp, "Original refused tool has a different display time")
        else:
            _require(job is not None, "Message result has missing or unsupported original tool material")
            _require(job.metadata.get("framework_binding_id") == binding.binding_id and job.call_id == record.call_id
                and job.tool_key == record.tool_key and job.tool_name == record.tool_name and job.status.value == record.status
                and job.input_payload == record.input
                and (projected_outputs[job.id] if projected_outputs is not None else job.output_payload) == record.output
                and job.summary == record.summary
                and job.trace_id == record.trace_id and job.started_at == record.started_at and job.completed_at == record.completed_at
                and record.approval_id is None, "Message result original tool material differs from its settled ToolJob")
        _require(record.call_id not in materials or materials[record.call_id] == material,
            "Message result has conflicting original tool materials")
        materials[record.call_id] = material
    ordered = sorted(materials.values(), key=lambda item: item.message.metadata["ordinal"])
    if verify_ordinary_sources and event_log is not None:
        _require({item["payload"].get("call_id") for item in _refusal_events(event_log)}
            == {item.record.call_id for item in ordered if item.record.job_id is None},
            "Terminal governance audit differs from its original refused tools")
    ordinals = sorted(ordinary_slots) if ordinary_slots is not None else list(range(1, len(ordered) + 1))
    _require(all(materials.get(key) == value for key, value in applied.items())
        and {item.record.job_id for item in ordered if item.record.job_id is not None} == set(by_job)
        and [item.message.metadata["ordinal"] for item in ordered] == ordinals,
        "Message result has an unprepared business tool or conflicting original ordinals")
    return ordered
