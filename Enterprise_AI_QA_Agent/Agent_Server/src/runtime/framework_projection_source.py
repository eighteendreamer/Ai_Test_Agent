"""Storage source for the SAME application part writers, not another finalizer.

No upstream counterpart (checked: FrameworkRuntimeResults, original RunItem
checkpoint and Session part writers, v4 §9.4): formal inputs have no message
stage. Keep the existing algorithms while writing receipts to the real source.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import logging

from src.runtime.postgres_runtime_owner import assert_runtime_owner
from src.schemas.controlled_case_admission import (
    ControlledCaseProjectionCheckpoint, ControlledCaseProjectionReceipts, read_result_checkpoint,
    ControlledCaseApplicationCheckpoint, ControlledCaseApplicationReceipts,
    ControlledCaseAssessmentCheckpoint, ControlledCaseSettlementCheckpoint,
    ControlledCaseApprovalResultCheckpoint, ControlledCaseApprovalProjectionCheckpoint, ControlledCaseApprovalApplicationCheckpoint,
    ControlledCaseApprovalAssessmentCheckpoint,
)
from src.schemas.framework_approval import approval_value_hash


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ControlledCaseProjectionSource:
    """Explicit RunItem storage, never a synthetic FrameworkMessageStage."""
    locked: object
    owner: object
    checkpoint: object
    original_input: object | None = field(default=None, repr=False, compare=False)

    @property
    def source_manifest(self):
        parts = (self.checkpoint.projection_receipts.model_dump(mode="json")
            if isinstance(self.checkpoint, ControlledCaseProjectionCheckpoint) else {})
        return {"runtime_result_asset": self.checkpoint.runtime_result_asset.model_dump(mode="json"),
            **{key: value for key, value in parts.items() if value is not None}}


@dataclass(frozen=True)
class PausedProjectionSource:
    """Adapt retained pause material to the SAME existing part algorithms."""
    stage: object
    owner: object
    asset: object

    @property
    def source_manifest(self):
        from src.schemas.framework_projection_commit import parse_paused_projection_parts

        raw = self.stage.source_manifest.get("paused_projection_parts")
        parts = (parse_paused_projection_parts(raw).model_dump(mode="json",
            exclude={"schema_version", "scope"}, exclude_none=True) if raw is not None else {})
        return {"runtime_result_asset": self.asset.model_dump(mode="json"), **parts}


def projection_snapshot_stage(source):
    return "paused" if isinstance(source, PausedProjectionSource) else "completed"


def read_paused_projection_source(cur, settings, binding, stage, task_id, *, owner=None):
    """One original-store adapter, shared by live part writes and proof reads."""
    from src.application.runtime.tool_job_service import ToolJobService
    from src.runtime.framework_approval_continuation import FrameworkApprovalContinuation
    from src.runtime.framework_runtime_results import require_paused_original_in_transaction
    from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
    from src.runtime.postgres_session_store import PostgresSessionStore
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore
    from src.runtime.framework_message_stages import message_stage_table, validate_message_stage
    from src.runtime.framework_runtime_results import _require

    cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE binding_id=%s FOR UPDATE", (binding.binding_id,))
    stored = cur.fetchone()
    _require(stored is not None and approval_value_hash(validate_message_stage(stored["record"]).model_dump(mode="json"))
        == approval_value_hash(stage.model_dump(mode="json")),
        "Paused projection source differs from its original stored stage")
    tasks = PostgresAgentTaskStore(settings, PostgresSessionStore(settings))
    continuation = FrameworkApprovalContinuation(settings, sessions=tasks._sessions,
        jobs=ToolJobService(PostgresToolJobStore(settings)))
    asset = require_paused_original_in_transaction(cur, tasks, binding, task_id,
        stage.source_manifest["paused_runtime_result_asset"], continuation=continuation)
    return PausedProjectionSource(stage, owner, asset)


def lock_projection_source(cur, settings, write, *, prepared=None):
    # Only formal cases have an independently locked RunItem checkpoint.
    # Session finalization retains its original proof on this cursor. Recheck
    # both physical rows after the Session write, including any trigger effects.
    if prepared is not None and isinstance(prepared[0], ControlledCaseProjectionSource):
        from src.runtime.framework_runtime_results import _require

        stage, task = prepared
        current = assert_runtime_owner(cur, settings, write.owner)
        cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s FOR UPDATE",
            (write.owner.task_id,))
        _require(stage.owner == write.owner and current is not None and current.attempt == stage.locked.attempt
            and current.item == stage.locked.item and cur.fetchone() == task,
            "Formal projection source changed after the Session precheck")
        return prepared
    return lock_result_source(cur, settings, write.owner, controlled_case_native=write.controlled_case_native,
        controlled_case_reader=write.controlled_case_reader)


def lock_result_source(cur, settings, owner, *, controlled_case_native=None, controlled_case_reader=None,
    allow_projected=False):
    from src.runtime.framework_runtime_results import lock_runtime_result_stage, _require

    if owner.binding.runtime_kind != "langgraph":
        stage, task = lock_runtime_result_stage(cur, settings, owner, allow_projected=allow_projected)
        if "paused_runtime_result_asset" not in (stage.source_manifest or {}):
            return stage, task
        source = read_paused_projection_source(cur, settings, owner.binding, stage,
            stage.source_manifest["paused_runtime_result_asset"].get("task_id"), owner=owner)
        _require(source.asset.binding == owner.binding, "Paused projection original binding changed")
        return source, task
    from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
    from src.runtime.controlled_case_results import require_retained_case_asset
    from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
    from src.schemas.controlled_case_task_input import ControlledCaseFinalizationTaskInputAsset
    from src.schemas.framework_runtime_result import FrameworkRuntimeResult

    _require(controlled_case_native is not None, "Formal projection requires its exact native original")
    tasks = PostgresAgentTaskStore(settings, None)
    reader = controlled_case_reader if controlled_case_reader is not None else ControlledCaseResultReader(tasks)
    _require(isinstance(reader, ControlledCaseResultReader) and reader._tasks._settings == settings,
        "Formal projection requires its explicit original storage reader")
    original, result, locked, task = reader.read_projection_source_in_transaction(cur, owner, controlled_case_native)
    _require(isinstance(original, ControlledCaseFinalizationTaskInputAsset), "Formal projection has no original result preparation")
    checkpoint = read_result_checkpoint(locked.attempt)
    _require(checkpoint is not None, "Formal projection has no retained original result")
    require_retained_case_asset(cur, settings, owner, original, checkpoint,
        FrameworkRuntimeResult.from_result(result).model_dump(mode="json"))
    return ControlledCaseProjectionSource(locked, owner, checkpoint, original_input=original), task


def source_input_message_id(source):
    return (None if isinstance(source, ControlledCaseProjectionSource) else
        source.stage.user_message_id if isinstance(source, PausedProjectionSource) else source.user_message_id)


def source_execution_sha256(source):
    return (source.checkpoint.admission.submission_sha256 if isinstance(source, ControlledCaseProjectionSource)
        else source.stage.execution_sha256 if isinstance(source, PausedProjectionSource) else source.execution_sha256)


def validate_projection_result(cur, settings, owner, source, task, raw):
    from src.runtime.framework_runtime_results import validate_runtime_result, _require

    if isinstance(source, PausedProjectionSource):
        _require(source.owner == owner and raw == source.asset.model_dump(mode="json"),
            "Paused projection result differs from its original source")
        return source.asset
    if not isinstance(source, ControlledCaseProjectionSource):
        return validate_runtime_result(cur, settings, owner, source, task, raw)
    asset = source.checkpoint.runtime_result_asset
    _require(raw == asset.model_dump(mode="json"), "Formal projection result differs from its original source")
    return asset


def save_projection_manifest(cur, settings, source, manifest, *, message_version):
    from src.runtime.framework_runtime_results import _require

    if isinstance(source, PausedProjectionSource):
        from src.runtime.framework_message_stages import message_stage_table, validate_message_stage
        from src.schemas.framework_projection_commit import parse_paused_projection_parts

        values = dict(manifest)
        _require(values.pop("runtime_result_asset", None) == source.asset.model_dump(mode="json"),
            "Paused projection cannot replace its retained original result")
        committed = "application_projection_commit" in values
        parts = parse_paused_projection_parts({"schema_version": 2 if committed else 1, **values})
        original = dict(source.stage.source_manifest)
        original["paused_projection_parts"] = parts.model_dump(mode="json")
        updated = validate_message_stage(source.stage.model_copy(update={"schema_version": max(42 if committed else 41, source.stage.schema_version),
            "source_manifest": original, "source_sha256": approval_value_hash(original)}).model_dump(mode="json"))
        assert_runtime_owner(cur, settings, source.owner)
        cur.execute(f"UPDATE {message_stage_table(settings)} SET record=%s::jsonb WHERE task_id=%s",
            (updated.model_dump_json(), updated.task_id))
        logger.info("framework_paused_projection_parts_recorded", extra={"task_id": source.owner.task_id,
            "binding_id": source.owner.binding.binding_id,
            "snapshot_receipt": parts.snapshot_projection_commit is not None,
            "event_receipt": parts.event_projection_commits is not None})
        return replace(source, stage=updated)
    if isinstance(source, ControlledCaseProjectionSource):
        _require(not isinstance(source.checkpoint, ControlledCaseSettlementCheckpoint),
            "Settled controlled projection is read-only")
        values = dict(manifest)
        _require(values.pop("runtime_result_asset", None) == source.checkpoint.runtime_result_asset.model_dump(mode="json"),
            "Formal projection cannot replace its retained result")
        completed = "application_projection_commit" in values
        parts = (ControlledCaseApplicationReceipts if completed else ControlledCaseProjectionReceipts).model_validate(values)
        if isinstance(source.checkpoint, ControlledCaseApprovalResultCheckpoint):
            reader, version = ((ControlledCaseApprovalAssessmentCheckpoint, 12)
                if isinstance(source.checkpoint, ControlledCaseAssessmentCheckpoint)
                else (ControlledCaseApprovalApplicationCheckpoint, 11) if completed
                else (ControlledCaseApprovalProjectionCheckpoint, 10))
        else:
            reader = (ControlledCaseAssessmentCheckpoint if isinstance(source.checkpoint, ControlledCaseAssessmentCheckpoint)
                else ControlledCaseApplicationCheckpoint if completed else ControlledCaseProjectionCheckpoint)
            version = 5 if reader is ControlledCaseAssessmentCheckpoint else 4 if completed else 3
        checkpoint = reader.model_validate({
            **source.checkpoint.model_dump(mode="json"), "schema_version": version,
            "projection_receipts": parts.model_dump(mode="json")})
        # A fresh DB clock AFTER the builder/SDK reads; keep the dual locks to commit.
        assert_runtime_owner(cur, settings, source.owner)
        source.locked.store._write_attempt(cur, source.locked.attempt.model_copy(update={
            "checkpoint_version": version, "checkpoint_payload": checkpoint.model_dump(mode="json")}))
        logger.info("controlled_case_projection_parts_recorded", extra={"task_id": source.owner.task_id,
            "run_item_id": checkpoint.admission.run_item_id, "checkpoint_version": version,
            "application_commit_in_transaction": completed, "run_item_completed": False})
        return replace(source, checkpoint=checkpoint)
    from src.runtime.framework_message_stages import message_stage_table, validate_message_stage

    updated = validate_message_stage(source.model_copy(update={"schema_version": max(message_version, source.schema_version),
        "source_manifest": manifest, "source_sha256": approval_value_hash(manifest)}).model_dump())
    cur.execute(f"UPDATE {message_stage_table(settings)} SET record=%s::jsonb WHERE task_id=%s",
        (updated.model_dump_json(), source.task_id))
    return updated
