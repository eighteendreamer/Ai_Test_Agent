"""Fence the original input/orchestration/runtime submission boundaries.

No upstream counterpart (checked: submit_v2, FrameworkApprovalRecovery,
LangGraph persistence, plan §14.2): pre-graph application phases have no native
graph task position. This journal records facts; it never creates successors.
"""
from __future__ import annotations

import asyncio
import json
import logging

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_runtime_owner import assert_runtime_owner, configure_runtime_owner_transaction, runtime_owner_table
from src.schemas.framework_approval import approval_value_hash
from src.schemas.framework_message_stage import FrameworkMessageStage, FrameworkPauseResumeLink, FrameworkSubmissionSource
from src.schemas.semantic_input import PreparedSemanticInput
from src.schemas.runtime_binding import RuntimeBinding


logger = logging.getLogger(__name__)


class FrameworkMessageStageRecoveryRequired(RuntimeError):
    pass


def _message_stage_material_codecs():
    """One codec catalogue for validation, claim compatibility and releases.

    These are the existing typed manifest materials, not a new proof or a
    whitelist for the source manifest's untyped application metadata.
    """
    from src.schemas.framework_graph_input import (
        FrameworkApprovalGraphInput, FrameworkPauseResumeGraphInput,
        FrameworkGraphInputAsset, FrameworkPreparedGraphInputAsset, parse_graph_input_asset,
    )
    from src.schemas.framework_observation_projection import FrameworkObservationAsset, FrameworkObservationCommits
    from src.schemas.framework_projection_commit import (
        FrameworkTurnMemoryIntent, FrameworkTurnMemoryPlan, FrameworkTurnMemoryExecution,
        FrameworkEventProjectionCommits, FrameworkSnapshotProjectionCommit, FrameworkProjectionCommit,
        FrameworkPausedProjectionParts, FrameworkPausedApplicationParts, parse_paused_projection_parts,
    )
    from src.schemas.framework_runtime_result import FrameworkRuntimeResultAsset, FrameworkPausedRuntimeResultAsset

    return {
        "post_commit_memory_intent": (FrameworkTurnMemoryIntent.model_validate, FrameworkTurnMemoryIntent),
        "post_commit_memory_plan": (FrameworkTurnMemoryPlan.model_validate, FrameworkTurnMemoryPlan),
        "post_commit_memory_execution": (lambda value: FrameworkTurnMemoryExecution.model_validate_json(
            json.dumps(value, ensure_ascii=False)), FrameworkTurnMemoryExecution),
        "approval_graph_inputs": (lambda values: {key: FrameworkApprovalGraphInput.model_validate(raw)
            for key, raw in values.items()}, dict[str, FrameworkApprovalGraphInput]),
        "pause_resume_graph_inputs": (lambda values: {key: FrameworkPauseResumeGraphInput.model_validate(raw)
            for key, raw in values.items()}, dict[str, FrameworkPauseResumeGraphInput]),
        "graph_input_asset": (parse_graph_input_asset, FrameworkGraphInputAsset | FrameworkPreparedGraphInputAsset),
        "observation_projection_asset": (FrameworkObservationAsset.model_validate, FrameworkObservationAsset),
        "observation_projection_commits": (FrameworkObservationCommits.model_validate, FrameworkObservationCommits),
        "event_projection_commits": (FrameworkEventProjectionCommits.model_validate, FrameworkEventProjectionCommits),
        "snapshot_projection_commit": (FrameworkSnapshotProjectionCommit.model_validate, FrameworkSnapshotProjectionCommit),
        "runtime_result_asset": (FrameworkRuntimeResultAsset.model_validate, FrameworkRuntimeResultAsset),
        "paused_runtime_result_asset": (FrameworkPausedRuntimeResultAsset.model_validate, FrameworkPausedRuntimeResultAsset),
        "paused_projection_parts": (parse_paused_projection_parts, FrameworkPausedProjectionParts | FrameworkPausedApplicationParts),
        "application_projection_commit": (FrameworkProjectionCommit.model_validate, FrameworkProjectionCommit),
        "semantic_input": (PreparedSemanticInput.model_validate, PreparedSemanticInput),
        "submission_source": (FrameworkSubmissionSource.model_validate, FrameworkSubmissionSource),
    }


def message_stage_material_readers():
    return {key: codec[0] for key, codec in _message_stage_material_codecs().items()}


def message_stage_material_schemas():
    """Offline definitions only; Python validators and execution rights remain separate."""
    from pydantic import TypeAdapter

    return {key: TypeAdapter(codec[1]).json_schema() for key, codec in _message_stage_material_codecs().items()}


def read_message_stage_material(key, value):
    return message_stage_material_readers()[key](value)


def require_pause_resume_link(stage, task):
    """Resolve the durable claimed continuation without trusting a caller's owner id."""
    from src.schemas.agent_task import FrameworkManualResumeTaskInput

    try:
        task_input = FrameworkManualResumeTaskInput.model_validate(task["input_payload"])
        binding = RuntimeBinding.model_validate(task["runtime_binding"])
    except (KeyError, TypeError, ValueError) as exc:
        raise FrameworkMessageStageRecoveryRequired(
            "Pause resume task has no valid durable continuation identity"
        ) from exc
    link = next((item for item in stage.pause_resumes if item.task_id == task.get("id")), None)
    if (task.get("operation") != "manual_resume" or link is None
        or task_input.continuation != link.intent
        or task.get("parent_task_id") != link.predecessor_task_id
        or task.get("reference_id") != link.intent.snapshot_id
        or task.get("attempt_id") != link.owner_attempt_id
        or task.get("session_id") != binding.session_id or task.get("turn_id") != binding.turn_id
        or stage.task_id != link.intent.origin_task_id or stage.binding_id != binding.binding_id
        or link.intent.projection_identity.binding != binding):
        raise FrameworkMessageStageRecoveryRequired("Pause resume task differs from its persisted owner lineage")
    return link


def _pause_message_predecessor(stage, task_id):
    if not stage.pause_resumes or stage.pause_resumes[-1].task_id != task_id:
        return None
    predecessor = stage.pause_resumes[0].predecessor_task_id
    if pause_resume_origin_task_id(stage, predecessor) in ((stage.source_manifest or {}).get("approval_graph_inputs") or {}):
        # Approval invocations are side continuations of the current message,
        # just as pause invocations are. Validate their frozen source before
        # anchoring at the message chain; neither side task replaces that chain.
        pause_resume_origin_input(stage)
        predecessor = stage.task_id
        for recovery in stage.recoveries:
            if recovery.predecessor_task_id != predecessor:
                break
            predecessor = recovery.task_id
    return predecessor


def pause_resume_origin_task_id(stage, predecessor_task_id):
    """Resolve application-only successors to their retained graph producer.

    Counterparts: original pause assets/lineage and immutable invocation history.
    This format/identity read grants no execution or claim authority.
    """
    originals = [stage, *(FrameworkMessageStage.model_validate(archive.original_stage)
        for archive in stage.paused_invocations.values())]
    producers = set()
    for original in originals:
        raw = (original.source_manifest or {}).get("paused_runtime_result_asset")
        if raw is None:
            continue
        identities = {raw["task_id"], *(link.task_id for link in original.approval_paused_finalizations),
            *(link.task_id for link in original.approval_paused_settlements)}
        if predecessor_task_id in identities:
            producers.add(raw["task_id"])
    if len(producers) > 1:
        raise FrameworkMessageStageRecoveryRequired("Pause successor has conflicting original invocation identities")
    return next(iter(producers)) if producers else predecessor_task_id


def pause_resume_origin_input(stage, *, predecessor_task_id=None):
    """Resolve the original invocation identity; this read grants no execution.

    Approval continuations reserve their own snapshot before entering the same
    native graph. The initial message's preparation cannot stand in for it.
    Reuse the frozen approval codec and binding checks, not a second asset.
    """
    from src.schemas.framework_graph_input import (
        FRAMEWORK_PAUSE_VERSION, FRAMEWORK_PAUSE_VERSION_KEY, FrameworkPreparedGraphInputAsset,
    )

    manifest = stage.source_manifest or {}
    raw_input = manifest.get("graph_input_asset")
    if not isinstance(raw_input, dict):
        raise FrameworkMessageStageRecoveryRequired("Pause continuation has no original prepared GraphInput")
    prepared = read_message_stage_material("graph_input_asset", raw_input)
    if not isinstance(prepared, FrameworkPreparedGraphInputAsset):
        raise FrameworkMessageStageRecoveryRequired("Pause continuation requires the original prepared GraphInput")
    predecessor_id = (predecessor_task_id if predecessor_task_id is not None else
        stage.pause_resumes[0].predecessor_task_id if stage.pause_resumes else stage.task_id)
    predecessor_id = pause_resume_origin_task_id(stage, predecessor_id)
    approvals = manifest.get("approval_graph_inputs") or {}
    if not isinstance(approvals, dict):
        raise FrameworkMessageStageRecoveryRequired("Approval pause preparation is not a material map")
    raw = approvals.get(predecessor_id)
    if raw is None:
        if stage.schema_version >= 37 and predecessor_id not in {stage.task_id, *(link.task_id for link in stage.recoveries)}:
            raise FrameworkMessageStageRecoveryRequired("Pause predecessor has no original invocation preparation")
        return prepared
    if stage.schema_version < 37:
        raise FrameworkMessageStageRecoveryRequired("Approval pause continuation requires message-stage v37")
    original = read_message_stage_material("approval_graph_inputs", {predecessor_id: raw})[predecessor_id]
    approval_input = original.graph_input_asset
    if (original.task_id != predecessor_id
        or approval_input.runtime_preparation.identity.binding != prepared.runtime_preparation.identity.binding
        or approval_input.runtime_preparation.identity.binding.binding_id != stage.binding_id
        or approval_input.feature_flags.get(FRAMEWORK_PAUSE_VERSION_KEY) != FRAMEWORK_PAUSE_VERSION):
        raise FrameworkMessageStageRecoveryRequired("Approval pause differs from its prepared invocation or binding")
    return approval_input


def require_pause_resume_recovery_position(stage, task, *, message_predecessor_id):
    """Anchor the complete pause chain at the original message recovery position."""
    link = require_pause_resume_link(stage, task)
    if _pause_message_predecessor(stage, link.task_id) != message_predecessor_id:
        raise FrameworkMessageStageRecoveryRequired("Pause resume recovery differs from its message and pause lineage")
    return link


def _validate_approval_settlement_lineage(stage, links, result, commit, *, paused=False):
    """One lineage algorithm; the caller has selected its original result scope."""
    finalizations = stage.approval_paused_finalizations if paused else stage.approval_finalizations
    previous = finalizations[-1] if finalizations else None
    predecessor, attempt, epoch = ((previous.task_id, previous.owner_attempt_id, previous.owner_epoch)
        if previous else (result.task_id, result.attempt_id, result.owner_epoch))
    identities = {result.task_id, *(link.task_id for link in finalizations)}
    reference = commit.snapshot_id if paused else stage.result_reference
    if paused:
        identities.update({stage.task_id, *(link.task_id for link in stage.recoveries),
            *(link.task_id for link in stage.pause_resumes), *(link.task_id for link in stage.approval_settlements)})
        owners = {(result.task_id, result.attempt_id, result.owner_epoch),
            *((link.task_id, link.owner_attempt_id, link.owner_epoch) for link in finalizations)}
        if (commit.task_id, commit.attempt_id, commit.owner_epoch) not in owners:
            raise FrameworkMessageStageRecoveryRequired("Paused approval settlement lost its original producer")
    for link in links:
        if (link.predecessor_task_id != predecessor or link.predecessor_attempt_id != attempt
            or link.predecessor_owner_epoch != epoch or link.task_id in identities
            or link.source_sha256 != stage.source_sha256 or link.execution_sha256 != stage.execution_sha256
            or link.model_calls_sha256 != commit.model_calls_sha256
            or link.result_reference != reference
            or reference != (commit.output_message_id or commit.snapshot_id)
            or link.result_sha256 != approval_value_hash(commit.model_dump(mode="json"))
            or (link.owner_attempt_id is None) != (link.owner_epoch is None)):
            raise FrameworkMessageStageRecoveryRequired("Paused approval settlement lineage differs from its original commit"
                if paused else "Approval settlement lineage differs from its projected commit")
        predecessor, attempt, epoch = link.task_id, link.owner_attempt_id, link.owner_epoch
        identities.add(link.task_id)


def _validate_approval_finalization_lineage(stage, links, result, identities):
    predecessor, attempt, epoch = result.task_id, result.attempt_id, result.owner_epoch
    for link in links:
        if (link.predecessor_task_id != predecessor or link.predecessor_attempt_id != attempt
            or link.predecessor_owner_epoch != epoch or link.task_id in identities
            or link.source_sha256 != result.source_sha256 or link.execution_sha256 != stage.execution_sha256
            or link.model_calls_sha256 != result.model_calls_sha256 or link.result_sha256 != result.asset_sha256
            or link.result_reference != result.runtime_result.snapshot.id
            or (link.owner_attempt_id is None) != (link.owner_epoch is None)):
            raise FrameworkMessageStageRecoveryRequired("Approval finalization lineage differs from its original result")
        predecessor, attempt, epoch = link.task_id, link.owner_attempt_id, link.owner_epoch
        identities.add(link.task_id)


def _validate_child_pause_lineage(stage):
    """Only the acknowledged pause suffix can grow between v8 admissions."""
    from src.application.runtime.turn_projection import PAUSE_EVENT_TYPES

    added = 0
    for prior, current in zip(stage.recoveries, stage.recoveries[1:]):
        if prior.pending_sha256_version != 8 or current.pending_sha256_version != 8:
            continue
        before, after = prior.native_event_references, current.native_event_references
        growth = len(after) - len(before)
        added += growth
        if (current.predecessor_task_id != prior.task_id
            or current.predecessor_owner_epoch <= prior.predecessor_owner_epoch
            or current.predecessor_attempt_id == prior.predecessor_attempt_id
            or after[:len(before)] != before or added > len(PAUSE_EVENT_TYPES)
            or (growth > 0 and stage.schema_version < 66)
            or (growth == 0) != (current.pending_sha256 == prior.pending_sha256)
            or any(getattr(current, key) != getattr(prior, key) for key in (
                "pending_source", "native_pending_proof", "source_sha256", "execution_sha256",
                "model_calls_sha256", "budget_sha256", "pause_request_sha256"))):
            raise FrameworkMessageStageRecoveryRequired("Child pause projection changed its admitted lineage")
    return added


def validate_message_stage(record):
    stage = FrameworkMessageStage.model_validate(record)
    if stage.schema_version == 1 and stage.recoveries:
        raise FrameworkMessageStageRecoveryRequired("Initial message stage v1 has no recovery lineage contract")
    predecessor, identities = stage.task_id, {stage.task_id}
    pause_links = {link.task_id: link for link in stage.pause_resumes}
    paused_recovery = next((item for item in reversed(stage.recoveries)
        if item.resume_phase == "native_continuing"), None)
    resumed_recovery = bool(stage.pause_resumes and paused_recovery and paused_recovery.pause_request_sha256)
    if resumed_recovery and stage.pause_resumes[0].predecessor_task_id != paused_recovery.task_id:
        raise FrameworkMessageStageRecoveryRequired("Inherited pause does not follow its last native continuation")
    for link in stage.recoveries:
        if link.predecessor_task_id != predecessor:
            # A projected native-pause owner is a side continuation of the
            # current message chain. Its settlement successor is still a
            # normal ``message_recover`` record, but the predecessor proof
            # must point at that pause owner rather than pretending the
            # original message attempt was lost again.
            pause = pause_links.get(link.predecessor_task_id)
            if pause is None or _pause_message_predecessor(stage, pause.task_id) != predecessor:
                raise FrameworkMessageStageRecoveryRequired("Initial message stage recovery lineage is invalid")
        if link.task_id in identities:
            raise FrameworkMessageStageRecoveryRequired("Initial message stage recovery lineage is invalid")
        assets = (link.source_sha256, link.execution_sha256, link.model_calls_sha256)
        if link.pause_request_sha256 is not None and (
            stage.schema_version < (63 if link.pending_sha256_version == 8 else 62)
            or link.resume_phase != "native_continuing"
        ):
            raise FrameworkMessageStageRecoveryRequired("Inherited pause requires a compatible native continuation")
        if link.resume_phase == "pause_finalizing":
            # Format validation only. Claim and writer admission must
            # separately prove the expired task/owner and finalizer scope.
            from src.schemas.framework_runtime_result import FrameworkRuntimeResultAsset

            raw = (stage.source_manifest or {}).get("runtime_result_asset")
            direct_pause = pause_links.get(link.predecessor_task_id)
            previous_finalizer = next((item for item in stage.recoveries
                if item.task_id == link.predecessor_task_id and item.resume_phase == "pause_finalizing"), None)
            pause = direct_pause or (pause_links.get(raw.get("task_id"))
                if previous_finalizer is not None and isinstance(raw, dict) else None)
            if (stage.schema_version < 35 or pause is None or not all(assets) or raw is None
                or stage.phase not in {"runtime_submitted", "projected"}):
                raise FrameworkMessageStageRecoveryRequired("Pause finalization has no compatible original result proof")
            original_result = FrameworkRuntimeResultAsset.model_validate(raw)
            if ((original_result.task_id, original_result.attempt_id, original_result.owner_epoch)
                    != (pause.task_id, pause.owner_attempt_id, pause.owner_epoch)
                or (direct_pause is not None and (link.predecessor_attempt_id, link.predecessor_owner_epoch)
                    != (pause.owner_attempt_id, pause.owner_epoch))
                or original_result.binding != pause.intent.projection_identity.binding
                or link.result_reference != original_result.runtime_result.snapshot.id
                or link.result_sha256 != original_result.asset_sha256
                or assets != (original_result.source_sha256, original_result.execution_sha256,
                    original_result.model_calls_sha256)):
                raise FrameworkMessageStageRecoveryRequired("Pause finalization differs from its original result lineage")
        if ((link.resume_phase == "orchestrated" and (stage.schema_version < 3 or not all(assets)))
            or (link.resume_phase == "orchestrating" and (stage.schema_version < 4
                or not link.source_sha256 or not link.model_calls_sha256 or link.execution_sha256 is not None))
            or (link.resume_phase == "runtime_submitted" and (stage.schema_version < 5
                or not all(assets) or not link.result_reference or not link.result_sha256))
            or (link.resume_phase == "finalizing" and (stage.schema_version < 11
                or not all(assets) or not link.result_reference or not link.result_sha256
                or "runtime_result_asset" not in (stage.source_manifest or {})))
            or (link.resume_phase == "settling" and (stage.schema_version < 22 or stage.phase != "projected"
                or not all(assets) or not link.result_reference or not link.result_sha256
                or link.result_reference != stage.result_reference
                or "application_projection_commit" not in (stage.source_manifest or {})))
            or (link.resume_phase == "settlement_only" and (stage.schema_version < 34 or stage.phase != "projected"
                or not all(assets) or not link.result_reference or not link.result_sha256
                or link.result_reference != stage.result_reference
                or "application_projection_commit" not in (stage.source_manifest or {})))
            or (link.resume_phase == "submitted" and any(assets))):
            raise FrameworkMessageStageRecoveryRequired("Message recovery phase has no matching frozen proof")
        if link.resume_phase == "native_continuing":
            from src.application.deep_agents.native_pending import NativePendingProof
            from src.runtime.framework_runtime_results import RESULT_KEY, runtime_result_source
            from src.schemas.framework_runtime_result import FrameworkRuntimeResultAsset

            try:
                pending_proof = NativePendingProof.model_validate(link.native_pending_proof)
            except (TypeError, ValueError) as exc:
                raise FrameworkMessageStageRecoveryRequired("Native continuation has no supported pending proof") from exc
            manifest = stage.source_manifest or {}
            native_source = runtime_result_source(stage)
            if resumed_recovery:
                # The native admission predates the separately authenticated
                # manual invocation. Its digest remains the original input.
                native_source.pop("pause_resume_graph_inputs", None)
            if (stage.schema_version < 46 or stage.phase not in {"runtime_submitted", "projected"} or not all(assets)
                or not link.pending_sha256 or link.result_reference is not None or link.result_sha256 is not None
                or (stage.schema_version >= 48 and link.pending_sha256_version not in {3, 4, 5, 6, 7, 8})
                or (stage.schema_version == 47 and link.pending_sha256_version != 2)
                or (stage.schema_version == 46 and link.pending_sha256_version is not None)
                or (link.pending_sha256_version == 8 and stage.schema_version < 61)
                or link.source_sha256 != approval_value_hash(native_source)
                or link.execution_sha256 != stage.execution_sha256
                or pending_proof.execution_authority is not False or pending_proof.checkpoint_namespace != ""):
                raise FrameworkMessageStageRecoveryRequired("Native continuation differs from its frozen pending stage")
            if link.pending_sha256_version in {4, 5, 6, 7}:
                source = link.pending_source
                if (stage.schema_version < 52 or source is None or source.binding.binding_id != stage.binding_id
                    or source.task_id not in identities or pending_proof.next_nodes != ("model",)):
                    raise FrameworkMessageStageRecoveryRequired("Model continuation has no exact original producer")
                if link.pending_sha256_version == 5 and stage.schema_version < 54:
                    raise FrameworkMessageStageRecoveryRequired("Unsent model continuation requires its ready-proof format")
                if link.pending_sha256_version == 6 and stage.schema_version < 55:
                    raise FrameworkMessageStageRecoveryRequired("Unstored model request requires its ready-proof format")
                if link.pending_sha256_version == 7 and stage.schema_version < 56:
                    raise FrameworkMessageStageRecoveryRequired("Unreserved model continuation requires its checkpoint proof format")
            elif link.pending_sha256_version == 8:
                source = link.pending_source
                if stage.schema_version >= 63 and not link.pause_request_sha256:
                    raise FrameworkMessageStageRecoveryRequired("Paused subagent projection requires its pause request")
                if (stage.schema_version < 61 or source is None
                    or source.binding.binding_id != stage.binding_id or source.task_id not in identities
                    or pending_proof.next_nodes != ("tools",)):
                    raise FrameworkMessageStageRecoveryRequired(
                        "Paused subagent continuation has no exact original producer")
            elif link.pending_source is not None:
                source = link.pending_source
                if (stage.schema_version < 53 or link.pending_sha256_version != 3
                    or source.binding.binding_id != stage.binding_id or source.task_id not in identities
                    or pending_proof.next_nodes != ("tools",)):
                    raise FrameworkMessageStageRecoveryRequired("Tools continuation has no exact original producer")
            if link.native_event_references is not None:
                from src.runtime.framework_event_completion import RuntimeEventReference

                references = [RuntimeEventReference.model_validate(item) for item in link.native_event_references]
                if (stage.schema_version < 51 or not references
                    or len({item.event_id for item in references}) != len(references)
                    or any(a.event_sequence >= b.event_sequence for a, b in zip(references, references[1:]))):
                    raise FrameworkMessageStageRecoveryRequired("Native continuation event inheritance is unsupported")
            elif link.pending_sha256_version == 8:
                raise FrameworkMessageStageRecoveryRequired(
                    "Paused subagent continuation has no original callback event references")
            raw_result = manifest.get(RESULT_KEY)
            if raw_result is not None:
                try:
                    result = FrameworkRuntimeResultAsset.model_validate(raw_result)
                except (TypeError, ValueError) as exc:
                    raise FrameworkMessageStageRecoveryRequired("Native continuation result asset is unsupported") from exc
                producer_task_id = (next(item.task_id for item in reversed(stage.recoveries)
                    if item.resume_phase == "native_continuing") if stage.schema_version >= 49 else link.task_id)
                expected_source = link.source_sha256
                if resumed_recovery:
                    resume = stage.pause_resumes[-1]
                    producer_task_id = resume.task_id
                    if ((result.attempt_id, result.owner_epoch) != (resume.owner_attempt_id, resume.owner_epoch)
                        or producer_task_id not in manifest.get("pause_resume_graph_inputs", {})):
                        raise FrameworkMessageStageRecoveryRequired("Resumed native result has no matching invocation")
                    expected_source = approval_value_hash(runtime_result_source(stage))
                if (result.task_id != producer_task_id or result.binding.binding_id != stage.binding_id
                    or result.source_sha256 != expected_source
                    or result.execution_sha256 != link.execution_sha256):
                    raise FrameworkMessageStageRecoveryRequired("Native continuation result differs from its admitted predecessor")
        elif (link.pending_source is not None or link.native_event_references is not None or link.pending_sha256 is not None or link.pending_sha256_version is not None
            or link.native_pending_proof is not None):
            raise FrameworkMessageStageRecoveryRequired("Non-native recovery cannot carry native pending authority")
        predecessor = link.task_id
        identities.add(link.task_id)
    child_pause_growth = _validate_child_pause_lineage(stage)
    if stage.pause_resumes:
        from src.schemas.framework_graph_input import FrameworkPreparedGraphInputAsset

        if stage.schema_version < 33 or stage.phase not in {"runtime_submitted", "projected"}:
            raise FrameworkMessageStageRecoveryRequired("Pause continuation has no compatible message-stage format")
        try:
            prepared = pause_resume_origin_input(stage)
        except (KeyError, TypeError, ValueError) as exc:
            raise FrameworkMessageStageRecoveryRequired("Pause continuation has no original prepared GraphInput") from exc
        if not isinstance(prepared, FrameworkPreparedGraphInputAsset):
            raise FrameworkMessageStageRecoveryRequired("Pause continuation requires the original prepared GraphInput")
        # Recovery links created after a projected pause are settlement
        # successors, not new pause predecessors. Anchor validation at the
        # first durable pause link and then follow the pause chain itself.
        predecessor = (stage.pause_resumes[0].predecessor_task_id
            if stage.pause_resumes else stage.task_id)
        previous_identity = prepared.runtime_preparation.identity
        identities = {stage.task_id, *(link.task_id for link in stage.recoveries)}
        for link in stage.pause_resumes:
            intent = link.intent
            if not intent.native_pause.matches_subagent_topology(prepared, stage.schema_version):
                raise FrameworkMessageStageRecoveryRequired("Subagent pause requires its frozen stage61 preparation")
            if intent.native_pause.schema_version == 2 and (
                stage.schema_version < 39
                or prepared.feature_flags.get("framework_approval_checkpoint_pause_version") != 1
            ):
                raise FrameworkMessageStageRecoveryRequired("Approval checkpoint pause requires its frozen stage39 preparation")
            if (link.predecessor_task_id != predecessor or intent.predecessor_task_id != predecessor
                or intent.origin_task_id != stage.task_id or intent.projection_identity.binding != previous_identity.binding
                or (intent.snapshot_id, intent.snapshot_version)
                    != (previous_identity.snapshot_id, previous_identity.snapshot_version)
                or intent.projection_identity.snapshot_id == previous_identity.snapshot_id
                or intent.projection_identity.snapshot_version != previous_identity.snapshot_version + 1
                or link.task_id in identities):
                raise FrameworkMessageStageRecoveryRequired("Pause continuation lineage or projection identity changed")
            identities.add(link.task_id)
            predecessor = link.task_id
            previous_identity = intent.projection_identity
    expected_assets = {"source_manifest": stage.phase != "submitted",
        "execution_request": stage.phase in {"orchestrated", "runtime_submitted", "projected"}}
    for field, required in expected_assets.items():
        payload = getattr(stage, field)
        digest = getattr(stage, "source_sha256" if field == "source_manifest" else "execution_sha256")
        if (required and (payload is None or digest != approval_value_hash(payload))) or (
            not required and (payload is not None or digest is not None)):
            raise FrameworkMessageStageRecoveryRequired(f"Initial message stage asset integrity failed: {field}")
    manifest = stage.source_manifest or {}
    if "submission_source" in manifest:
        transition = FrameworkSubmissionSource.model_validate(manifest["submission_source"])
        if (stage.schema_version < 65 or "graph_input_asset" not in manifest
            or transition.before_sha256 != manifest.get("runtime_source_sha256")):
            raise FrameworkMessageStageRecoveryRequired("Graph submission source differs from its admission")
    elif stage.schema_version >= 65 and "graph_input_asset" in manifest and not child_pause_growth:
        # A Stage63/64 chain can advance directly to 66. Its immutable v8
        # links still bind the entire pre-65 source without a fabricated transition.
        raise FrameworkMessageStageRecoveryRequired("Graph submission source is missing")
    if (stage.schema_version >= 25 and "application_projection_commit" in manifest
        and "runtime_result_asset" in manifest and "post_commit_memory_intent" not in manifest):
        raise FrameworkMessageStageRecoveryRequired("Application commit v25 lost its original Memory intent")
    if (stage.schema_version >= 26 and "application_projection_commit" in manifest
        and "runtime_result_asset" in manifest and "post_commit_memory_plan" not in manifest):
        raise FrameworkMessageStageRecoveryRequired("Application commit v26 lost its frozen Memory plan")
    if "post_commit_memory_intent" in manifest:
        from src.schemas.framework_projection_commit import FrameworkTurnMemoryIntent

        if (stage.schema_version < 25 or stage.phase not in {"runtime_submitted", "projected"}
            or "runtime_result_asset" not in manifest or "application_projection_commit" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Memory intent has no atomic application commit or compatible format")
        asset = read_message_stage_material("runtime_result_asset", manifest["runtime_result_asset"])
        intent = read_message_stage_material("post_commit_memory_intent", manifest["post_commit_memory_intent"])
        if intent != FrameworkTurnMemoryIntent.from_result_asset(asset):
            raise FrameworkMessageStageRecoveryRequired("Memory intent differs from its frozen original result")
    if "post_commit_memory_plan" in manifest:
        from src.runtime.framework_application_projection import build_turn_memory_plan

        if (stage.schema_version < 26 or stage.phase not in {"runtime_submitted", "projected"}
            or "runtime_result_asset" not in manifest or "application_projection_commit" not in manifest
            or "post_commit_memory_intent" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Memory plan has no atomic application commit or compatible format")
        asset = read_message_stage_material("runtime_result_asset", manifest["runtime_result_asset"])
        plan = read_message_stage_material("post_commit_memory_plan", manifest["post_commit_memory_plan"])
        expected = build_turn_memory_plan(asset, schema_version=plan.schema_version)
        if plan != expected:
            raise FrameworkMessageStageRecoveryRequired("Memory plan differs from its frozen original result")
        intent = read_message_stage_material("post_commit_memory_intent", manifest["post_commit_memory_intent"])
        if (plan.effect_id != intent.effect_id or plan.requested != intent.requested
            or plan.runtime_result_asset_sha256 != intent.runtime_result_asset_sha256
            or plan.source_snapshot_id != intent.source_snapshot_id):
            raise FrameworkMessageStageRecoveryRequired("Memory plan differs from its atomic Memory intent")
    if "post_commit_memory_execution" in manifest:
        if (stage.schema_version < 27 or stage.phase not in {"runtime_submitted", "projected"}
            or "post_commit_memory_plan" not in manifest or "application_projection_commit" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Memory execution has no compatible frozen plan format")
        plan = read_message_stage_material("post_commit_memory_plan", manifest["post_commit_memory_plan"])
        execution = read_message_stage_material("post_commit_memory_execution", manifest["post_commit_memory_execution"])
        if (execution.schema_version == 2 and stage.schema_version < 30):
            raise FrameworkMessageStageRecoveryRequired(
                "Memory embedding receipts require message-stage v30"
            )
        if (execution.effect_id != plan.effect_id
            or execution.session_id != plan.session_id
            or execution.turn_id != plan.turn_id
            or execution.binding_fingerprint != plan.binding_fingerprint
            or execution.runtime_result_asset_sha256 != plan.runtime_result_asset_sha256
            or execution.source_snapshot_id != plan.source_snapshot_id
            or execution.plan_asset_sha256 != plan.asset_sha256):
            raise FrameworkMessageStageRecoveryRequired("Memory execution differs from its frozen plan")
        request_ids = {item.request_id for item in plan.requests}
        plan_by_id = {item.request_id: item for item in plan.requests}
        if any(item.request_id not in request_ids
            or plan_by_id[item.request_id].ordinal != item.ordinal for item in execution.row_receipts):
            raise FrameworkMessageStageRecoveryRequired("Memory execution contains an unknown frozen request")
        from src.schemas.framework_projection_commit import (
            turn_memory_embedding_input_sha256,
            turn_memory_embedding_operation_id,
        )
        if any(item.request_id not in request_ids
            or plan_by_id[item.request_id].ordinal != item.ordinal
            or item.operation_id != turn_memory_embedding_operation_id(plan.effect_id, item.request_id)
            or item.request_sha256 != turn_memory_embedding_input_sha256(plan_by_id[item.request_id].request)
            for item in execution.embedding_receipts):
            raise FrameworkMessageStageRecoveryRequired("Memory execution contains an invalid embedding operation")
        if execution.state == "completed" and {item.request_id for item in execution.row_receipts} != request_ids:
            raise FrameworkMessageStageRecoveryRequired("Completed Memory execution is missing a row receipt")
    if "pause_resume_graph_inputs" in manifest:
        originals = manifest["pause_resume_graph_inputs"]
        if (stage.schema_version < 36 or stage.phase not in {"runtime_submitted", "projected"}
            or not isinstance(originals, dict) or not originals or "graph_input_asset" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Pause graph preparation has no compatible message stage format")
        initial = read_message_stage_material("graph_input_asset", manifest["graph_input_asset"])
        if initial.schema_version != 2 or initial.runtime_preparation.identity.binding.binding_id != stage.binding_id:
            raise FrameworkMessageStageRecoveryRequired("Pause graph preparation has no original prepared binding")
        topology_exclusions = {"runtime_preparation", "asset_sha256"}
        for task_id, original in read_message_stage_material("pause_resume_graph_inputs", originals).items():
            link = pause_links.get(task_id)
            prepared = original.graph_input_asset
            invocation = initial
            if original.invocation_source_task_id is not None:
                if (stage.schema_version < 38 or not stage.pause_resumes
                    or original.invocation_source_task_id != pause_resume_origin_task_id(stage, stage.pause_resumes[0].predecessor_task_id)
                    or original.invocation_source_task_id not in manifest.get("approval_graph_inputs", {})):
                    raise FrameworkMessageStageRecoveryRequired("Pause graph preparation has no compatible invocation source")
                invocation = pause_resume_origin_input(stage)
            events = prepared.runtime_preparation.initial_state.get("event_log") or []
            event = events[-1] if events and isinstance(events[-1], dict) else {}
            payload = event.get("payload") or {}
            if (link is None or original.task_id != task_id
                or (original.attempt_id, original.owner_epoch) != (link.owner_attempt_id, link.owner_epoch)
                or prepared.runtime_preparation.identity != link.intent.projection_identity
                or prepared.model_dump(exclude=topology_exclusions) != invocation.model_dump(exclude=topology_exclusions)
                or event.get("type") != "turn.resumed" or not isinstance(payload, dict)
                or payload.get("resume_at") != "native_checkpoint" or payload.get("snapshot_id") != link.intent.snapshot_id
                or payload.get("checkpoint_id") != link.intent.native_pause.checkpoint_id
                or payload.get("interrupt_id") != link.intent.native_pause.interrupt_id):
                raise FrameworkMessageStageRecoveryRequired("Pause graph preparation differs from its original invocation")
    if "approval_graph_inputs" in manifest:
        originals = manifest["approval_graph_inputs"]
        if (stage.schema_version < 16 or stage.phase not in {"runtime_submitted", "projected"}
            or not isinstance(originals, dict) or not originals or "graph_input_asset" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Approval graph input has no compatible message stage format")
        initial = read_message_stage_material("graph_input_asset", manifest["graph_input_asset"])
        if (initial.schema_version != 2 or initial.runtime_preparation.identity.binding.binding_id != stage.binding_id
            or manifest.get("binding_fingerprint") != initial.runtime_preparation.identity.binding.fingerprint):
            raise FrameworkMessageStageRecoveryRequired("Approval graph input has no original prepared binding")
        for task_id, original in read_message_stage_material("approval_graph_inputs", originals).items():
            if stage.schema_version < original.graph_input_asset.required_message_stage_version:
                raise FrameworkMessageStageRecoveryRequired("Approval preparation has no compatible message stage format")
            if original.graph_input_asset.native_pause_topology != initial.native_pause_topology:
                raise FrameworkMessageStageRecoveryRequired("Approval graph input changed its original pause topology")
            if (original.task_id != task_id
                or original.graph_input_asset.feature_flags.get("framework_approval_pause_version")
                    != initial.feature_flags.get("framework_approval_pause_version")
                or original.graph_input_asset.runtime_preparation.identity.binding != initial.runtime_preparation.identity.binding):
                raise FrameworkMessageStageRecoveryRequired("Approval graph input differs from its original task or binding")
            if original.graph_input_asset.feature_flags.get("result_projection_version") != initial.feature_flags.get("result_projection_version"):
                raise FrameworkMessageStageRecoveryRequired("Approval graph input changed its original result projection contract")
            if original.graph_input_asset.feature_flags.get("terminal_event_projection_version") != initial.feature_flags.get("terminal_event_projection_version"):
                raise FrameworkMessageStageRecoveryRequired("Approval graph input changed its original terminal event projection contract")
            if original.graph_input_asset.feature_flags.get("structured_output_version") != initial.feature_flags.get("structured_output_version"):
                raise FrameworkMessageStageRecoveryRequired("Approval graph input changed its original structured output contract")
            if original.graph_input_asset.feature_flags.get("summary_coverage_version") != initial.feature_flags.get("summary_coverage_version"):
                raise FrameworkMessageStageRecoveryRequired("Approval graph input changed its original native summary coverage contract")
            verification_versions = (initial.feature_flags.get("verification_projection_version"),
                original.graph_input_asset.feature_flags.get("verification_projection_version"))
            if 2 in verification_versions:
                from src.schemas.framework_verification_projection import VERIFICATION_PREPARATION_KEY

                if (verification_versions != (2, 2)
                    or original.graph_input_asset.runtime_preparation.initial_state["context_bundle"][VERIFICATION_PREPARATION_KEY]
                    != initial.runtime_preparation.initial_state["context_bundle"][VERIFICATION_PREPARATION_KEY]):
                    raise FrameworkMessageStageRecoveryRequired("Approval graph input changed its original Verification preparation")
            if original.graph_input_asset.harness_settings != initial.harness_settings:
                raise FrameworkMessageStageRecoveryRequired("Approval graph input changed its original Harness settings")
    if "graph_input_asset" in manifest:
        graph_input = read_message_stage_material("graph_input_asset", manifest["graph_input_asset"])
        if stage.schema_version < graph_input.required_message_stage_version:
            raise FrameworkMessageStageRecoveryRequired("Graph tool material has no compatible message stage format")
        if graph_input.schema_version == 2 and (stage.schema_version < 12
            or graph_input.runtime_preparation.identity.binding.binding_id != stage.binding_id):
            raise FrameworkMessageStageRecoveryRequired("Prepared graph input has no compatible message stage binding")
    observation_keys = {"observation_projection_asset", "observation_projection_commits"}
    if observation_keys.intersection(manifest):
        if (stage.schema_version < 10 or stage.phase not in {"runtime_submitted", "projected"}
            or "runtime_result_asset" not in manifest or not observation_keys.issubset(manifest)):
            raise FrameworkMessageStageRecoveryRequired("Observation projection has no matching message stage format")
        read_message_stage_material("observation_projection_asset", manifest["observation_projection_asset"])
        read_message_stage_material("observation_projection_commits", manifest["observation_projection_commits"])
    if "event_projection_commits" in manifest:
        if (stage.schema_version < 9 or stage.phase not in {"runtime_submitted", "projected"}
            or "runtime_result_asset" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Event projection has no matching message stage format")
        read_message_stage_material("event_projection_commits", manifest["event_projection_commits"])
    if "snapshot_projection_commit" in manifest:
        if (stage.schema_version < 8 or stage.phase not in {"runtime_submitted", "projected"}
            or "runtime_result_asset" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Snapshot projection has no matching message stage format")
        read_message_stage_material("snapshot_projection_commit", manifest["snapshot_projection_commit"])
    if "runtime_result_asset" in manifest:
        if stage.schema_version < 7 or stage.phase not in {"runtime_submitted", "projected"}:
            raise FrameworkMessageStageRecoveryRequired("Runtime result has no matching message stage format")
        result = read_message_stage_material("runtime_result_asset", manifest["runtime_result_asset"])
        if result.task_id in manifest.get("approval_graph_inputs", {}) and stage.schema_version < 17:
            raise FrameworkMessageStageRecoveryRequired("Approval runtime result has no compatible message stage format")
    if "paused_runtime_result_asset" in manifest:
        if (stage.schema_version < 40 or stage.phase != "runtime_submitted"
            or {"runtime_result_asset", "application_projection_commit"}.intersection(manifest)):
            raise FrameworkMessageStageRecoveryRequired("Paused runtime result requires its distinct stage40 format")
        paused = read_message_stage_material("paused_runtime_result_asset", manifest["paused_runtime_result_asset"])
        if paused.task_id not in manifest.get("approval_graph_inputs", {}):
            raise FrameworkMessageStageRecoveryRequired("Paused runtime result has no original approval preparation")
    if "paused_projection_parts" in manifest:
        if stage.schema_version < 41 or "paused_runtime_result_asset" not in manifest:
            raise FrameworkMessageStageRecoveryRequired("Paused projection parts require original stage41 pause material")
        parts = read_message_stage_material("paused_projection_parts", manifest["paused_projection_parts"])
        if parts.schema_version == 2 and stage.schema_version < 42:
            raise FrameworkMessageStageRecoveryRequired("Paused application commit requires original stage42 parts")
    if stage.approval_finalizations:
        if (stage.schema_version < 18 or "runtime_result_asset" not in manifest
            or stage.phase not in {"runtime_submitted", "projected"}):
            raise FrameworkMessageStageRecoveryRequired("Approval finalization has no compatible message stage format")
        result = read_message_stage_material("runtime_result_asset", manifest["runtime_result_asset"])
        if result.task_id not in manifest.get("approval_graph_inputs", {}):
            raise FrameworkMessageStageRecoveryRequired("Approval finalization has no original approval result")
        _validate_approval_finalization_lineage(stage, stage.approval_finalizations, result, identities)
    if stage.approval_paused_finalizations:
        if (stage.schema_version < 44 or stage.phase != "runtime_submitted"
            or "paused_runtime_result_asset" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Paused approval finalization requires original stage44 material")
        result = read_message_stage_material("paused_runtime_result_asset", manifest["paused_runtime_result_asset"])
        _validate_approval_finalization_lineage(stage, stage.approval_paused_finalizations, result,
            identities | {link.task_id for link in stage.approval_paused_settlements})
    if "application_projection_commit" in manifest:
        if stage.schema_version < 6 or stage.phase not in {"runtime_submitted", "projected"}:
            raise FrameworkMessageStageRecoveryRequired("Application commit has no matching message stage format")
        read_message_stage_material("application_projection_commit", manifest["application_projection_commit"])
    if stage.approval_settlements:
        if (stage.schema_version < 23 or stage.phase != "projected"
            or "application_projection_commit" not in manifest or "runtime_result_asset" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Approval settlement has no projected commit format")
        commit = read_message_stage_material("application_projection_commit", manifest["application_projection_commit"])
        result = read_message_stage_material("runtime_result_asset", manifest["runtime_result_asset"])
        if result.task_id not in manifest.get("approval_graph_inputs", {}):
            raise FrameworkMessageStageRecoveryRequired("Approval settlement has no original approval result")
        _validate_approval_settlement_lineage(stage, stage.approval_settlements, result, commit)
    if stage.approval_paused_settlements:
        if (stage.schema_version < 43 or stage.phase != "runtime_submitted"
            or "paused_runtime_result_asset" not in manifest or "paused_projection_parts" not in manifest):
            raise FrameworkMessageStageRecoveryRequired("Paused approval settlement requires original stage43 application material")
        result = read_message_stage_material("paused_runtime_result_asset", manifest["paused_runtime_result_asset"])
        parts = read_message_stage_material("paused_projection_parts", manifest["paused_projection_parts"])
        if parts.schema_version != 2:
            raise FrameworkMessageStageRecoveryRequired("Paused approval settlement requires its original application commit")
        _validate_approval_settlement_lineage(stage, stage.approval_paused_settlements, result,
            parts.application_projection_commit, paused=True)
    if "semantic_input" in manifest:
        semantic = read_message_stage_material("semantic_input", manifest["semantic_input"])
        if semantic.request is not None and semantic.invocation_parameters is None:
            raise FrameworkMessageStageRecoveryRequired("Persisted semantic input has no invocation contract")
    elif manifest.get("semantic_input_required") and stage.phase != "orchestrating":
        raise FrameworkMessageStageRecoveryRequired("Execution was frozen without its prepared semantic input")
    _validate_paused_invocations(stage)
    return stage


def _validate_paused_invocations(stage):
    """Keep archived application scopes separate from the live source.

    No upstream counterpart (checked: original stage/source adapters, pause
    continuation identity and v4 §11): native checkpoints do not retain our
    application receipts. This is immutable history, never recovery admission.
    """
    from src.runtime.framework_runtime_results import runtime_result_source
    from src.schemas.framework_projection_commit import FrameworkPausedApplicationParts

    for task_id, archive in stage.paused_invocations.items():
        raw = archive.original_stage
        if (stage.schema_version < 45 or "paused_invocations" in raw
            or approval_value_hash(raw) != archive.original_stage_sha256):
            raise FrameworkMessageStageRecoveryRequired("Paused invocation archive has no original flat stage45 history")
        original = validate_message_stage(raw)
        manifest = original.source_manifest or {}
        asset = read_message_stage_material("paused_runtime_result_asset", manifest.get("paused_runtime_result_asset"))
        parts = FrameworkPausedApplicationParts.model_validate(manifest.get("paused_projection_parts"))
        link = next((item for item in stage.pause_resumes if item.task_id == archive.resumed_by_task_id), None)
        authors = {asset.task_id, *(item.task_id for item in original.approval_paused_finalizations),
            *(item.task_id for item in original.approval_paused_settlements)}
        if (task_id != asset.task_id or original.task_id != stage.task_id or original.binding_id != stage.binding_id
            or original.input_sha256 != stage.input_sha256 or original.execution_sha256 != stage.execution_sha256
            or asset.source_sha256 != approval_value_hash(runtime_result_source(original))
            or parts.application_projection_commit.snapshot_id != asset.runtime_result.snapshot.id
            or link is None or link.predecessor_task_id not in authors
            or link.intent.snapshot_id != asset.runtime_result.snapshot.id
            or link.intent.snapshot_version != asset.runtime_result.snapshot.version
            or link.intent.native_pause.model_dump(mode="json") != asset.runtime_result.pending_turn["native_pause"]):
            raise FrameworkMessageStageRecoveryRequired("Paused invocation history differs from its original continuation")


def message_stage_table(settings):
    return f"{settings.database.postgres_agent_task_table}_message_stage"


def initialize_message_stages(cur, settings):
    cur.execute(f"""CREATE TABLE IF NOT EXISTS {message_stage_table(settings)} (
        task_id TEXT PRIMARY KEY REFERENCES {settings.database.postgres_agent_task_table}(id) ON DELETE CASCADE,
        binding_id TEXT NOT NULL UNIQUE REFERENCES {runtime_owner_table(settings)}(binding_id) ON DELETE CASCADE,
        record JSONB NOT NULL
    )""")


def admit_message_stage(cur, settings, task):
    cur.execute("SELECT clock_timestamp() AS now")
    now = cur.fetchone()["now"]
    record = FrameworkMessageStage(task_id=task["id"], binding_id=task["runtime_binding"]["binding_id"],
        input_sha256=task["input_hash"], user_message_id=task["user_message_id"], phase="submitted",
        created_at=now, updated_at=now)
    cur.execute(f"INSERT INTO {message_stage_table(settings)}(task_id,binding_id,record) VALUES(%s,%s,%s::jsonb)",
        (record.task_id, record.binding_id, record.model_dump_json()))


def message_runtime_source_hash(session, user_message_id):
    """Compare runtime inputs while allowing only recorded lease/lifecycle changes.

    No upstream counterpart (checked: Session ownership/status projections,
    plan §14.2): a checkpoint cannot validate inputs that precede the graph.
    Only the current user message's delivery status is transport bookkeeping.
    """
    metadata = {key: value for key, value in session.metadata.items()
        if not key.startswith(("turn_lease_", "continuation_lease_")) and key != "control"}
    control = {key: value for key, value in (session.metadata.get("control") or {}).items()
        if key not in {"control_state", "is_interrupted", "preserve_resources"}}
    if control:
        metadata["control"] = control
    messages = []
    for message in session.messages:
        if message.metadata.get("delivery_status") == "queued" and message.id != user_message_id:
            continue
        value = message.model_dump(mode="json")
        if message.id == user_message_id:
            value["metadata"].pop("delivery_status", None)
        messages.append(value)
    return approval_value_hash({"session": {name: getattr(session, name) for name in
        ("id", "title", "project_id", "mode_key", "selected_agent", "preferred_model", "session_mode", "runtime_mode")},
        "metadata": metadata, "messages": messages})


def mode_registry_hash(modes):
    return approval_value_hash([mode.model_dump(mode="json") for mode in modes])


def message_source_manifest(session, binding, payload, *, modes=None, semantic_input_required=False):
    """Freeze references/digests, excluding leases and raw message contents.

    This manifest describes inputs observed at admission. It is not an archive
    of mutable external Memory/Skill/Prompt services or the later graph state.
    """
    metadata = {key: value for key, value in session.metadata.items()
        if not key.startswith(("turn_lease_", "continuation_lease_"))}
    value = {"binding_fingerprint": binding.fingerprint, "session_revision": session.state_revision,
        "payload_sha256": approval_value_hash(payload.model_dump(mode="json")),
        "project_id": session.project_id, "mode_key": session.mode_key,
        "selected_agent": session.selected_agent, "preferred_model": session.preferred_model,
        "session_mode": session.session_mode.value, "runtime_mode": session.runtime_mode.value,
        "metadata_sha256": approval_value_hash(metadata),
        "message_sources": [{"message_id": message.id, "sha256": approval_value_hash(message.model_dump(mode="json"))}
            for message in session.messages]}
    users = [message.id for message in session.messages
        if message.role.value == "user" and message.metadata.get("turn_id") == binding.turn_id]
    if len(users) == 1 and modes is not None:
        value.update(runtime_source_sha256=message_runtime_source_hash(session, users[0]),
            mode_registry_sha256=mode_registry_hash(modes))
    if semantic_input_required:
        from src.runtime.framework_orchestration_artifact import orchestration_artifact

        value["semantic_input_required"] = True
        value["orchestration_artifact"] = orchestration_artifact().model_dump(mode="json")
    return value


class FrameworkMessageStages:
    def __init__(self, tasks):
        self._tasks, self._settings = tasks, tasks._settings
        self._table = message_stage_table(self._settings)

    def require_worker_compatibility(self, cur, binding, capabilities):
        # The caller already holds the Session/owner/task locks. Do not use
        # _get_record here: that would check an earlier, separate transaction.
        cur.execute(f"SELECT record FROM {self._table} WHERE binding_id=%s FOR SHARE", (binding.binding_id,))
        row = cur.fetchone()
        if row is not None:
            return capabilities.require_message_stage_format(row["record"])

    def _get_record(self, task_id, session_id, *, for_capability=False):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT stage.record FROM {self._tasks._tasks} task LEFT JOIN {self._table} stage "
                "ON stage.binding_id=task.runtime_binding->>'binding_id' "
                f"AND EXISTS(SELECT 1 FROM {self._tasks._tasks} source "
                "WHERE source.id=stage.task_id AND source.session_id=task.session_id "
                "AND source.runtime_binding=task.runtime_binding) "
                "AND (stage.task_id=task.id OR (task.operation='message_recover' AND task.reference_id=stage.task_id) "
                "OR (%s AND task.operation IN ('approval_resume','approval_recover','framework_reconcile'))) "
                "WHERE task.id=%s AND task.session_id=%s", (for_capability, task_id, session_id))
            row = cur.fetchone()
            if row is None:
                raise KeyError(task_id)
            return row["record"]

    def get(self, task_id, session_id, *, include_continuations=False):
        # Read-only material access; accepting a continuation reference here
        # never changes _advance's message-only write authority.
        record = self._get_record(task_id, session_id, for_capability=include_continuations)
        return validate_message_stage(record) if record else None

    def get_original_prepared_graph_input(self, binding):
        from src.schemas.framework_graph_input import FrameworkPreparedGraphInputAsset

        binding = RuntimeBinding.model_validate(binding)
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT stage.record FROM {self._table} stage "
                f"JOIN {self._tasks._tasks} source ON source.id=stage.task_id "
                "WHERE stage.binding_id=%s AND source.session_id=%s AND source.operation='message' "
                "AND source.runtime_binding=%s::jsonb",
                (binding.binding_id, binding.session_id,
                    json.dumps(binding.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)))
            row = cur.fetchone()
        if row is None:
            raise FrameworkMessageStageRecoveryRequired(
                "Original prepared graph input is missing for the runtime binding")
        try:
            stage = validate_message_stage(row["record"])
            raw = (stage.source_manifest or {}).get("graph_input_asset")
            if raw is None:
                raise FrameworkMessageStageRecoveryRequired(
                    "Original prepared graph input is missing from its source manifest")
            asset = read_message_stage_material("graph_input_asset", raw)
        except FrameworkMessageStageRecoveryRequired:
            raise
        except (KeyError, TypeError, ValueError) as exc:
            raise FrameworkMessageStageRecoveryRequired(
                "Original prepared graph input is invalid for the runtime binding") from exc
        if (not isinstance(asset, FrameworkPreparedGraphInputAsset)
            or stage.binding_id != binding.binding_id
            or asset.runtime_preparation.identity.binding != binding):
            raise FrameworkMessageStageRecoveryRequired(
                "Original prepared graph input differs from the runtime binding")
        return asset

    def get_version(self, task_id, session_id):
        # Read the binding's original message format for continuations too;
        # do not parse a future strict schema or grant its execution rights.
        record = self._get_record(task_id, session_id, for_capability=True)
        return record.get("schema_version", 3) if isinstance(record, dict) else record

    async def begin(self, owner, sources):
        return await self._advance(owner, expected="submitted", phase="orchestrating",
            values={"source_manifest": sources, "source_sha256": approval_value_hash(sources),
                "owner_epoch": owner.owner_epoch, "owner_attempt_id": owner.attempt_id})

    async def freeze_execution(self, owner, request):
        if (request.runtime_binding != owner.binding or request.session_id != owner.binding.session_id
            or request.turn_id != owner.binding.turn_id):
            raise ValueError("Frozen execution request does not match the original message binding")
        payload = request.model_dump(mode="json")
        return await self._advance(owner, expected="orchestrating", phase="orchestrated",
            values={"execution_request": payload, "execution_sha256": approval_value_hash(payload)})

    async def freeze_semantic_input(self, owner, prepared):
        prepared = PreparedSemanticInput.model_validate_json(prepared.model_dump_json())
        saved = await self._advance(owner, expected="orchestrating", phase="orchestrating", values={},
            semantic_input=prepared.model_dump(mode="json"))
        logger.info("framework_semantic_input_frozen", extra={"task_id": owner.task_id,
            "binding_id": owner.binding.binding_id, "source_sha256": saved.source_sha256,
            "model_key": prepared.model_key, "skip_reason": prepared.skip_reason})
        return PreparedSemanticInput.model_validate(saved.source_manifest["semantic_input"])

    async def submit_runtime(self, owner):
        return await self._advance(owner, expected="orchestrated", phase="runtime_submitted", values={})

    async def resume_orchestrated(self, owner, *, modes):
        return await self._advance(owner, expected="orchestrated", phase="orchestrated",
            values={"owner_epoch": owner.owner_epoch, "owner_attempt_id": owner.attempt_id},
            recovery_modes_sha256=mode_registry_hash(modes))

    async def resume_orchestrating(self, owner, *, modes):
        return await self._advance(owner, expected="orchestrating", phase="orchestrating",
            values={"owner_epoch": owner.owner_epoch, "owner_attempt_id": owner.attempt_id},
            recovery_modes_sha256=mode_registry_hash(modes))

    async def projected(self, owner, reference):
        return await self._advance(owner, expected="runtime_submitted", phase="projected",
            values={"result_reference": reference})

    async def projected_pause_resume(self, owner, reference):
        """ACK the unique Session commit for the current persisted pause owner."""
        if not reference:
            raise ValueError("Pause resume projection requires a durable result reference")

        def project():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                session = self._tasks._lock_session(cur, owner.binding.session_id)
                configure_runtime_owner_transaction(cur, self._settings)
                assert_runtime_owner(cur, self._settings, owner)
                cur.execute(f"SELECT * FROM {self._tasks._tasks} WHERE id=%s FOR UPDATE", (owner.task_id,))
                task = cur.fetchone()
                cur.execute(f"SELECT record FROM {self._table} WHERE binding_id=%s FOR UPDATE",
                    (owner.binding.binding_id,))
                row = cur.fetchone()
                if row is None:
                    raise FrameworkMessageStageRecoveryRequired("Pause resume projection has no original message stage")
                stage = validate_message_stage(row["record"])
                link = require_pause_resume_link(stage, task) if task is not None else None
                if (task is None or task["status"] != "running" or task["attempt_id"] != owner.attempt_id
                    or task["lease_token"] != owner.owner_token or task["runtime_binding"] != owner.binding.model_dump(mode="json")
                    or link is None or (link.owner_attempt_id, link.owner_epoch) != (owner.attempt_id, owner.owner_epoch)
                    or (stage.owner_attempt_id, stage.owner_epoch) != (owner.attempt_id, owner.owner_epoch)):
                    raise FrameworkMessageStageRecoveryRequired("Pause resume projection differs from its live owner")
                from src.runtime.framework_application_projection import require_application_commit

                commit = require_application_commit(cur, self._settings, session, owner.binding, stage)
                expected_reference = commit.output_message_id or commit.snapshot_id
                if reference != expected_reference:
                    raise FrameworkMessageStageRecoveryRequired("Pause resume projection reference differs from its committed result")
                if stage.phase == "projected":
                    if stage.result_reference != expected_reference:
                        raise FrameworkMessageStageRecoveryRequired("Pause resume projected reference changed")
                    return stage
                if stage.phase != "runtime_submitted" or stage.result_reference is not None:
                    raise FrameworkMessageStageRecoveryRequired("Pause resume stage is not awaiting its application ACK")
                cur.execute("SELECT clock_timestamp() AS now")
                updated = validate_message_stage(stage.model_copy(update={
                    "phase": "projected", "result_reference": expected_reference,
                    "updated_at": cur.fetchone()["now"],
                }).model_dump())
                cur.execute(f"UPDATE {self._table} SET record=%s::jsonb WHERE task_id=%s",
                    (updated.model_dump_json(), stage.task_id))
                return updated

        saved = await asyncio.to_thread(project)
        logger.info("framework_pause_resume_projected", extra={
            "session_id": owner.binding.session_id, "binding_id": owner.binding.binding_id,
            "task_id": owner.task_id, "attempt_id": owner.attempt_id,
            "owner_epoch": owner.owner_epoch, "result_reference": saved.result_reference,
        })
        return saved

    async def projected_approval(self, owner, reference):
        from src.runtime.framework_approval_finalization import acknowledge_finalization

        return await asyncio.to_thread(acknowledge_finalization, self._settings, owner, reference)

    async def resume_finalizing(self, owner):
        """Adopt only application writes after checking the successor's proof."""
        return await self._advance(owner, expected="runtime_submitted", phase="runtime_submitted",
            values={"owner_epoch": owner.owner_epoch, "owner_attempt_id": owner.attempt_id})

    async def resume_native_continuing(self, owner, *, modes):
        """Adopt only a lock-revalidated settled ordinary pending checkpoint."""
        return await self._advance(owner, expected="runtime_submitted", phase="runtime_submitted",
            values={"owner_epoch": owner.owner_epoch, "owner_attempt_id": owner.attempt_id},
            recovery_modes_sha256=mode_registry_hash(modes))

    async def begin_pause_resume(self, owner, continuation):
        """Persist the claimed native-pause owner on the original message stage."""
        from src.infrastructure.storage_utils import ensure_utc_datetime
        from src.runtime.framework_tool_materials import invocation_objects_to_verify, with_verified_tool_objects
        from src.schemas.agent_task import FrameworkManualResumeTaskInput
        from src.schemas.framework_graph_input import (
            FRAMEWORK_PAUSE_VERSION, FRAMEWORK_PAUSE_VERSION_KEY,
            FrameworkNativePause, FrameworkPauseResumeIntent, FrameworkPreparedGraphInputAsset,
        )

        intent = FrameworkPauseResumeIntent.model_validate(continuation)

        def begin(*, verified_tools):
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                session = self._tasks._lock_session(cur, owner.binding.session_id)
                configure_runtime_owner_transaction(cur, self._settings)
                assert_runtime_owner(cur, self._settings, owner)
                cur.execute(f"SELECT * FROM {self._tasks._tasks} WHERE id=%s FOR UPDATE", (owner.task_id,))
                task = cur.fetchone()
                cur.execute(f"SELECT record FROM {self._table} WHERE binding_id=%s FOR UPDATE",
                    (owner.binding.binding_id,))
                stage_row = cur.fetchone()
                if stage_row is None:
                    raise FrameworkMessageStageRecoveryRequired("Pause resume has no original message stage")
                stage = validate_message_stage(stage_row["record"])
                if task is None:
                    raise FrameworkMessageStageRecoveryRequired("Pause resume task disappeared before stage admission")
                task_input = FrameworkManualResumeTaskInput.model_validate(task["input_payload"])
                if (task["operation"] != "manual_resume" or task["status"] != "running"
                    or task["attempt_id"] != owner.attempt_id or task["runtime_binding"] != owner.binding.model_dump(mode="json")
                    or task["parent_task_id"] != intent.predecessor_task_id
                    or task["reference_id"] != intent.snapshot_id or task_input.continuation != intent
                    or task_input.continuation.projection_identity.binding != owner.binding):
                    raise FrameworkMessageStageRecoveryRequired("Pause resume differs from its running owner or request")
                if stage.task_id != intent.origin_task_id or stage.binding_id != owner.binding.binding_id:
                    raise FrameworkMessageStageRecoveryRequired("Pause resume does not reference the original message stage")

                # Replays of the same claimed owner must be idempotent.
                # Resolve the existing link before requiring the stage to be
                # unprojected; a projected retry is handled as ACK-only by
                # SessionService and must never re-enter the graph.
                links = list(stage.pause_resumes)
                if any(link.task_id == owner.task_id for link in links):
                    existing = next(link for link in links if link.task_id == owner.task_id)
                    if (existing.intent == intent and existing.predecessor_task_id == task["parent_task_id"]
                        and existing.owner_attempt_id == owner.attempt_id and existing.owner_epoch == owner.owner_epoch
                        and (stage.owner_attempt_id, stage.owner_epoch) == (owner.attempt_id, owner.owner_epoch)):
                        return stage
                    raise FrameworkMessageStageRecoveryRequired("Pause resume task already has a different stage owner")
                if (session["status"] != "running" or not session["lease_active"]
                    or (session["metadata"] or {}).get("turn_lease_token") != owner.owner_token):
                    raise FrameworkMessageStageRecoveryRequired("Pause resume requires a running session lease")
                if (stage.phase != "runtime_submitted" or not stage.source_manifest
                    or "runtime_result_asset" in stage.source_manifest
                    or "application_projection_commit" in stage.source_manifest):
                    raise FrameworkMessageStageRecoveryRequired("Pause resume stage is not an unprojected submitted runtime")
                prepared = read_message_stage_material("graph_input_asset", stage.source_manifest.get("graph_input_asset"))
                if (not isinstance(prepared, FrameworkPreparedGraphInputAsset)
                    or prepared.runtime_preparation.identity.binding != owner.binding
                    or prepared.feature_flags.get(FRAMEWORK_PAUSE_VERSION_KEY) != FRAMEWORK_PAUSE_VERSION):
                    raise FrameworkMessageStageRecoveryRequired("Pause resume has no compatible frozen GraphInput")

                approval_sources = (stage.source_manifest or {}).get("approval_graph_inputs") or {}
                invocation_task_id = pause_resume_origin_task_id(stage, intent.predecessor_task_id)
                approval_origin = (not links and invocation_task_id in approval_sources)
                predecessor_id = (links[-1].task_id if links else
                    intent.predecessor_task_id if approval_origin else stage.current_task_id)
                if links:
                    previous_identity = links[-1].intent.projection_identity
                elif approval_origin:
                    approval = read_message_stage_material("approval_graph_inputs", approval_sources)[invocation_task_id]
                    previous_identity = approval.graph_input_asset.runtime_preparation.identity
                else:
                    previous_identity = prepared.runtime_preparation.identity
                if (intent.predecessor_task_id != predecessor_id
                    or (intent.snapshot_id, intent.snapshot_version)
                        != (previous_identity.snapshot_id, previous_identity.snapshot_version)):
                    raise FrameworkMessageStageRecoveryRequired("Pause resume predecessor or frozen snapshot changed")
                cur.execute(f"SELECT * FROM {self._tasks._tasks} WHERE id=%s FOR SHARE", (predecessor_id,))
                predecessor = cur.fetchone()
                if (predecessor is None or predecessor["status"] != "paused"
                    or predecessor["runtime_binding"] != owner.binding.model_dump(mode="json")
                    or predecessor["turn_id"] != owner.binding.turn_id):
                    raise FrameworkMessageStageRecoveryRequired("Pause resume predecessor is no longer paused")
                from src.runtime.framework_message_recovery import require_paused_message_lineage

                require_paused_message_lineage(cur, self._tasks, stage, predecessor, owner.binding, intent.native_pause)

                snapshot = self._tasks._latest_snapshot(cur, owner.binding.session_id)
                state = (snapshot or {}).get("graph_state") or {}
                pending = state.get("pending_turn") or {}
                metadata_pending = ((session.get("metadata") or {}).get("pending_turn") or {})
                try:
                    pause = FrameworkNativePause.model_validate(pending.get("native_pause"))
                except (TypeError, ValueError) as exc:
                    raise FrameworkMessageStageRecoveryRequired("Pause resume snapshot has no native pause proof") from exc
                snapshot_mismatch = []
                if snapshot is None or str(snapshot["id"]) != intent.snapshot_id: snapshot_mismatch.append("snapshot_id")
                if snapshot is None or snapshot["version"] != intent.snapshot_version: snapshot_mismatch.append("snapshot_version")
                if snapshot is None or snapshot["stage"] != "paused": snapshot_mismatch.append("snapshot_stage")
                if (snapshot is not None and ensure_utc_datetime(snapshot["created_at"])
                    != ensure_utc_datetime(previous_identity.snapshot_created_at)):
                    snapshot_mismatch.append("created_at")
                if intent.native_pause != pause: snapshot_mismatch.append("native_pause")
                if pending.get("turn_id") != owner.binding.turn_id: snapshot_mismatch.append("pending_turn")
                if (state.get("model_response_summary") or {}).get("native_pause") != pause.model_dump(mode="json"): snapshot_mismatch.append("model_pause")
                if (state.get("context_bundle") or {}).get("runtime_binding") != owner.binding.model_dump(mode="json"): snapshot_mismatch.append("state_binding")
                if metadata_pending.get("native_pause") != pause.model_dump(mode="json"): snapshot_mismatch.append("metadata_pause")
                if metadata_pending.get("turn_id") != owner.binding.turn_id: snapshot_mismatch.append("metadata_turn")
                if snapshot_mismatch:
                    raise FrameworkMessageStageRecoveryRequired("Pause resume snapshot or Session checkpoint changed: " + ",".join(snapshot_mismatch))

                objects = invocation_objects_to_verify(cur, self._settings, owner.binding, state, verified_tools)
                if objects is not None:
                    return objects
                cur.execute("SELECT clock_timestamp() AS now")
                now = cur.fetchone()["now"]
                link = FrameworkPauseResumeLink(task_id=owner.task_id, predecessor_task_id=predecessor_id,
                    owner_attempt_id=owner.attempt_id, owner_epoch=owner.owner_epoch, intent=intent)
                from src.runtime.framework_application_projection import require_paused_application_commit
                from src.schemas.framework_message_stage import FrameworkPausedInvocationArchive

                manifest = dict(stage.source_manifest)
                archives = dict(stage.paused_invocations)
                if "paused_runtime_result_asset" in manifest:
                    require_paused_application_commit(cur, self._settings, session, owner.binding, stage)
                    producer_id = manifest["paused_runtime_result_asset"]["task_id"]
                    if producer_id in archives:
                        raise FrameworkMessageStageRecoveryRequired("Original pause invocation was already archived")
                    raw = stage.model_dump(mode="json", exclude={"paused_invocations"})
                    archives[producer_id] = FrameworkPausedInvocationArchive(resumed_by_task_id=owner.task_id,
                        original_stage=raw, original_stage_sha256=approval_value_hash(raw))
                    manifest.pop("paused_runtime_result_asset")
                    manifest.pop("paused_projection_parts")
                saved = validate_message_stage(stage.model_copy(update={
                    "schema_version": max(45 if archives else 33, stage.schema_version),
                    "owner_attempt_id": owner.attempt_id,
                    "owner_epoch": owner.owner_epoch,
                    "pause_resumes": [*links, link],
                    "paused_invocations": archives,
                    "source_manifest": manifest, "source_sha256": approval_value_hash(manifest),
                    "approval_paused_finalizations": [] if archives else stage.approval_paused_finalizations,
                    "approval_paused_settlements": [] if archives else stage.approval_paused_settlements,
                    "updated_at": now,
                }).model_dump())
                assert_runtime_owner(cur, self._settings, owner)
                cur.execute(f"UPDATE {self._table} SET record=%s::jsonb WHERE task_id=%s",
                    (saved.model_dump_json(), stage.task_id))
                if archives:
                    logger.info("framework_paused_invocation_archived", extra={"task_id": owner.task_id,
                        "binding_id": owner.binding.binding_id, "archived_producer_ids": list(archives)})
                return saved

        try:
            saved = await asyncio.to_thread(with_verified_tool_objects, self._settings, begin)
        except Exception as exc:
            logger.warning("framework_pause_resume_stage_rejected", extra={
                "task_id": owner.task_id, "session_id": owner.binding.session_id,
                "binding_id": owner.binding.binding_id, "owner_epoch": owner.owner_epoch,
                "error_type": type(exc).__name__})
            raise
        logger.info("framework_pause_resume_stage_started", extra={
            "task_id": owner.task_id, "session_id": owner.binding.session_id,
            "binding_id": owner.binding.binding_id, "owner_epoch": owner.owner_epoch,
            "snapshot_id": intent.snapshot_id, "origin_task_id": intent.origin_task_id})
        return saved

    async def record_pause_resume_graph_input(self, owner, raw):
        frozen, _ = await self.freeze_pause_resume_graph_input(owner, raw)
        return frozen

    async def freeze_pause_resume_graph_input(self, owner, raw, *, continuation=None):
        """Freeze this invocation before graph I/O, under its original pause owner."""
        from src.schemas.framework_graph_input import FrameworkPauseResumeGraphInput, FrameworkPreparedGraphInputAsset
        from src.runtime.framework_runtime_results import lock_runtime_result_stage, RESULT_KEY, COMMIT_KEY
        from src.runtime.framework_tool_materials import (
            OriginalToolInputs, read_invocation_tool_materials, with_verified_tool_objects,
        )

        asset = FrameworkPreparedGraphInputAsset.model_validate(raw)

        def save(*, verified_tools):
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                stage, task = lock_runtime_result_stage(cur, self._settings, owner)
                require_pause_resume_link(stage, task)
                manifest = dict(stage.source_manifest or {})
                if RESULT_KEY in manifest or COMMIT_KEY in manifest:
                    raise FrameworkMessageStageRecoveryRequired("Pause graph preparation cannot change a completed source")
                materials = read_invocation_tool_materials(cur, self._settings, owner, manifest, asset,
                    continuation=continuation, verified_tools=verified_tools)
                if isinstance(materials, OriginalToolInputs):
                    return materials
                inputs = dict(manifest.get("pause_resume_graph_inputs") or {})
                if owner.task_id in inputs:
                    original = FrameworkPauseResumeGraphInput.model_validate(inputs[owner.task_id])
                    if ((original.task_id, original.attempt_id, original.owner_epoch)
                        != (owner.task_id, owner.attempt_id, owner.owner_epoch) or original.graph_input_asset != asset):
                        raise FrameworkMessageStageRecoveryRequired("Original pause graph preparation is immutable")
                    return original, materials
                predecessor_id = stage.pause_resumes[0].predecessor_task_id
                predecessor_id = pause_resume_origin_task_id(stage, predecessor_id)
                source_task_id = (predecessor_id
                    if predecessor_id in manifest.get("approval_graph_inputs", {}) else None)
                original = FrameworkPauseResumeGraphInput(task_id=owner.task_id, attempt_id=owner.attempt_id,
                    owner_epoch=owner.owner_epoch, graph_input_asset=asset, invocation_source_task_id=source_task_id)
                value = original.model_dump(mode="json")
                inputs[owner.task_id] = value
                manifest["pause_resume_graph_inputs"] = inputs
                cur.execute("SELECT clock_timestamp() AS now")
                updated = validate_message_stage(stage.model_copy(update={"schema_version": max(
                    38 if source_task_id is not None else 36, stage.schema_version),
                    "source_manifest": manifest, "source_sha256": approval_value_hash(manifest),
                    "updated_at": cur.fetchone()["now"]}).model_dump(mode="json"))
                assert_runtime_owner(cur, self._settings, owner)
                cur.execute(f"UPDATE {self._table} SET record=%s::jsonb WHERE binding_id=%s",
                    (updated.model_dump_json(), owner.binding.binding_id))
                return original, materials

        try:
            frozen, materials = await asyncio.to_thread(with_verified_tool_objects, self._settings, save)
        except Exception as exc:
            logger.warning("framework_pause_resume_graph_input_rejected", extra={"task_id": owner.task_id,
                "binding_id": owner.binding.binding_id, "error_type": type(exc).__name__})
            raise
        logger.info("framework_pause_resume_graph_input_frozen", extra={"task_id": owner.task_id,
            "binding_id": owner.binding.binding_id, "owner_epoch": owner.owner_epoch,
            "asset_sha256": frozen.graph_input_asset.asset_sha256, "applied_tool_count": len(materials)})
        return frozen, materials

    async def record_graph_input(self, owner, asset, *, submission_source=None):
        from src.schemas.framework_graph_input import parse_graph_input_asset

        frozen = parse_graph_input_asset(asset)
        transition = (FrameworkSubmissionSource.model_validate(submission_source)
            if submission_source is not None else None)
        saved = await self._advance(owner, expected="runtime_submitted", phase="runtime_submitted", values={},
            graph_input_asset=frozen.model_dump(mode="json"), submission_source=transition)
        logger.info("framework_graph_input_frozen", extra={"task_id": owner.task_id,
            "binding_id": owner.binding.binding_id, "owner_epoch": owner.owner_epoch,
            "graph_input_schema_version": frozen.schema_version, "message_stage_schema_version": saved.schema_version,
            "asset_sha256": frozen.asset_sha256, "submission_source_bound": transition is not None})
        return saved

    async def _advance(self, owner, *, expected, phase, values, recovery_modes_sha256=None,
        semantic_input=None, graph_input_asset=None, submission_source=None):
        # Snapshot mutable caller dictionaries before crossing the thread boundary.
        values = json.loads(json.dumps(values, ensure_ascii=False, allow_nan=False))

        def advance():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                configure_runtime_owner_transaction(cur, self._settings)
                assert_runtime_owner(cur, self._settings, owner)
                cur.execute(f"SELECT * FROM {self._tasks._tasks} WHERE id=%s FOR UPDATE", (owner.task_id,))
                task = cur.fetchone()
                cur.execute(f"SELECT record FROM {self._table} WHERE binding_id=%s FOR UPDATE", (owner.binding.binding_id,))
                row = cur.fetchone()
                if row is None:
                    raise FrameworkMessageStageRecoveryRequired("Initial message stage admission is missing")
                original = validate_message_stage(row["record"])
                resuming_frozen = (task["operation"] == "message_recover" and original.recoveries
                    and original.recoveries[-1].resume_phase == "orchestrated")
                resuming_prepared = (task["operation"] == "message_recover" and original.recoveries
                    and original.recoveries[-1].resume_phase == "orchestrating")
                resuming_projected = (task["operation"] == "message_recover" and original.recoveries
                    and original.recoveries[-1].resume_phase in {"runtime_submitted", "finalizing", "pause_finalizing"})
                resuming_native = (task["operation"] == "message_recover" and original.recoveries
                    and original.recoveries[-1].resume_phase == "native_continuing")
                if (task is None or task["operation"] not in {"message", "message_recover"} or task["status"] != "running"
                    or task["runtime_binding"] != owner.binding.model_dump(mode="json")
                    or task["attempt_id"] != owner.attempt_id or task["lease_token"] != owner.owner_token
                    or original.binding_id != owner.binding.binding_id or original.input_sha256 != task["input_hash"]
                    or original.user_message_id != task["user_message_id"] or original.current_task_id != owner.task_id):
                    raise FrameworkMessageStageRecoveryRequired("Initial message stage identity differs from its origin")
                if original.phase != expected or (expected != "submitted" and recovery_modes_sha256 is None
                    and not resuming_projected and (
                    original.owner_epoch != owner.owner_epoch or original.owner_attempt_id != owner.attempt_id)):
                    raise FrameworkMessageStageRecoveryRequired("Initial message stage has already started; reconcile its origin")
                if expected == "orchestrating" and "orchestration_artifact" in (original.source_manifest or {}):
                    from src.runtime.framework_orchestration_artifact import require_orchestration_artifact

                    require_orchestration_artifact(original.source_manifest["orchestration_artifact"])
                if semantic_input is not None:
                    prepared = PreparedSemanticInput.model_validate(semantic_input)
                    if prepared.request is not None:
                        context = prepared.request.trace_context
                        if (context.get("session_id") != owner.binding.session_id
                            or context.get("turn_id") != owner.binding.turn_id
                            or context.get("trace_id") != task["trace_id"]
                            or context.get("logical_call_id") != "input_orchestration:semantic_intent:v1"):
                            raise FrameworkMessageStageRecoveryRequired("Semantic input differs from its admitted message identity")
                    manifest = dict(original.source_manifest)
                    if "semantic_input" in manifest:
                        if manifest["semantic_input"] != semantic_input:
                            raise FrameworkMessageStageRecoveryRequired("Prepared semantic input is immutable")
                        return original
                    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

                    if PostgresFrameworkModelCalls(self._settings)._snapshot(cur, owner.binding).calls:
                        raise FrameworkMessageStageRecoveryRequired("Semantic input must be frozen before model reservation")
                    manifest["semantic_input"] = semantic_input
                    values.update(source_manifest=manifest, source_sha256=approval_value_hash(manifest))
                if graph_input_asset is not None:
                    from src.schemas.framework_graph_input import parse_graph_input_asset

                    asset = parse_graph_input_asset(graph_input_asset)
                    if (asset.session_id != owner.binding.session_id
                        or asset.turn_id != owner.binding.turn_id
                        or asset.trace_id != task["trace_id"]
                        or asset.checkpoint_namespace != owner.binding.checkpoint_namespace
                        or (asset.schema_version == 2 and asset.runtime_preparation.identity.binding != owner.binding)):
                        raise FrameworkMessageStageRecoveryRequired("Graph input asset differs from its runtime binding")
                    manifest = dict(original.source_manifest or {})
                    transition = submission_source.model_dump(mode="json") if submission_source is not None else None
                    if "graph_input_asset" in manifest:
                        if manifest["graph_input_asset"] != graph_input_asset:
                            raise FrameworkMessageStageRecoveryRequired("Graph input asset is immutable")
                        if manifest.get("submission_source") != transition:
                            raise FrameworkMessageStageRecoveryRequired("Graph submission source is immutable")
                        return original
                    manifest["graph_input_asset"] = graph_input_asset
                    if asset.schema_version == 2:
                        values["schema_version"] = max(asset.required_message_stage_version, original.schema_version)
                    if submission_source is not None:
                        from src.runtime.framework_message_recovery import _runtime_session

                        session = self._tasks._lock_session(cur, owner.binding.session_id)
                        current = _runtime_session(cur, self._tasks, session)
                        if (submission_source.before_sha256 != manifest.get("runtime_source_sha256")
                            or submission_source.after_sha256 != message_runtime_source_hash(current, original.user_message_id)):
                            raise FrameworkMessageStageRecoveryRequired("Graph submission source changed before freezing")
                        manifest["submission_source"] = transition
                        values["schema_version"] = max(65, original.schema_version)
                    values.update(source_manifest=manifest, source_sha256=approval_value_hash(manifest))
                if (recovery_modes_sha256 is not None or (resuming_frozen and expected == "orchestrated")
                    or resuming_projected or (resuming_native and recovery_modes_sha256 is not None)):
                    from src.runtime.framework_message_recovery import require_message_recovery_claim

                    if (task["operation"] != "message_recover" or (recovery_modes_sha256 is not None
                        and (original.source_manifest or {}).get("mode_registry_sha256") != recovery_modes_sha256)):
                        raise FrameworkMessageStageRecoveryRequired("Frozen message mode sources changed")
                    session = self._tasks._lock_session(cur, owner.binding.session_id)
                    require_message_recovery_claim(cur, self._tasks, session, owner.binding, task,
                        {"task_id": owner.task_id, "attempt_id": owner.attempt_id, "owner_epoch": owner.owner_epoch})
                    if resuming_native and (expected != "runtime_submitted" or phase != "runtime_submitted"):
                        raise FrameworkMessageStageRecoveryRequired("Native continuation cannot change message stage before graph completion")
                    if resuming_projected and phase == "projected":
                        from src.runtime.framework_application_projection import require_application_commit

                        commit = require_application_commit(cur, self._settings, session, owner.binding, original)
                        if values.get("result_reference") != (commit.output_message_id or commit.snapshot_id):
                            raise FrameworkMessageStageRecoveryRequired("Recovered application result reference changed")
                        cur.execute(f"UPDATE {self._settings.database.postgres_session_table} SET status='completed', "
                            "metadata=jsonb_set(metadata,'{control}',COALESCE(metadata->'control','{}'::jsonb) || %s::jsonb), "
                            "state_revision=state_revision+1,updated_at=clock_timestamp() WHERE id=%s",
                            (json.dumps(commit.control), owner.binding.session_id))
                if resuming_prepared and phase in {"orchestrated", "runtime_submitted"}:
                    from src.runtime.framework_message_recovery import _require_frozen_sources, prepared_model_call
                    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

                    session = self._tasks._lock_session(cur, owner.binding.session_id)
                    _require_frozen_sources(cur, self._tasks, session, original)
                    prepared, call = prepared_model_call(original, owner.binding,
                        PostgresFrameworkModelCalls(self._settings)._snapshot(cur, owner.binding))
                    if prepared.request is not None and (call is None or call.phase != "completed"):
                        raise FrameworkMessageStageRecoveryRequired("Recovered semantic input has no settled result")
                if expected == "submitted":
                    if task["operation"] == "message_recover":
                        from src.runtime.framework_message_recovery import require_message_recovery_claim

                        session = self._tasks._lock_session(cur, owner.binding.session_id)
                        require_message_recovery_claim(cur, self._tasks, session, owner.binding, task,
                            {"task_id": owner.task_id, "attempt_id": owner.attempt_id, "owner_epoch": owner.owner_epoch})
                    self._require_input(cur, owner, task, values["source_manifest"])
                cur.execute("SELECT clock_timestamp() AS now")
                saved = validate_message_stage(original.model_copy(update={**values,
                    "schema_version": max(values.get("schema_version", 3), original.schema_version),
                    "phase": phase, "updated_at": cur.fetchone()["now"]}).model_dump())
                cur.execute(f"UPDATE {self._table} SET record=%s::jsonb WHERE task_id=%s", (saved.model_dump_json(), original.task_id))
                # Native and object verification can outlive the lease while the
                # Session lock blocks renewal. Roll back the entire transition.
                assert_runtime_owner(cur, self._settings, owner)
                return saved

        try:
            saved = await asyncio.to_thread(advance)
        except Exception as exc:
            logger.warning("framework_message_stage_rejected", extra={"task_id": owner.task_id,
                "binding_id": owner.binding.binding_id, "expected_phase": expected, "target_phase": phase,
                "error_type": type(exc).__name__})
            raise
        logger.info("framework_message_stage_advanced", extra={"task_id": owner.task_id,
            "binding_id": saved.binding_id, "owner_epoch": owner.owner_epoch, "phase": saved.phase})
        return saved

    def _require_input(self, cur, owner, task, sources):
        if (sources["payload_sha256"] != approval_value_hash(task["input_payload"])
            or sources["project_id"] != task["project_id"]):
            raise FrameworkMessageStageRecoveryRequired("Initial message stage input changed after admission")
        if self._tasks._v2_input_hash(task["input_payload"], owner.binding) == task["input_hash"]:
            return
        from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

        ledger = PostgresFrameworkModelCalls(self._settings)
        cur.execute("SELECT to_regclass(%s) AS table_name", (ledger.budgets_table,))
        if cur.fetchone()["table_name"] is None:
            raise FrameworkMessageStageRecoveryRequired("Initial message stage input budget cannot be verified")
        policy = ledger._policy(cur, owner.binding.binding_id)
        if self._tasks._v2_input_hash(task["input_payload"], owner.binding, policy) != task["input_hash"]:
            raise FrameworkMessageStageRecoveryRequired("Initial message stage input digest differs from its admission")
