"""Recover admitted inputs before orchestration or from a frozen request.

No upstream counterpart (checked: FrameworkApprovalRecovery, owner/stage
journals, LangGraph interrupts/persistence, plan §14.2): a graph cannot restore
an application phase that has never entered it. Never reset a terminal task.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
import hashlib
import json
import logging
from uuid import NAMESPACE_URL, uuid5

from psycopg import sql
from pydantic import ValidationError

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_message_stages import (
    FrameworkMessageStageRecoveryRequired, message_stage_table, validate_message_stage, message_runtime_source_hash,
)
from src.runtime.postgres_framework_model_calls import (
    PostgresFrameworkModelCalls, FrameworkModelBudgetMissing, FrameworkModelRecoveryRequired,
)
from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction, lock_owner_row
from src.schemas.agent_task import AgentTaskCommandV2
from src.schemas.framework_approval import approval_value_hash
from src.schemas.framework_message_stage import FrameworkMessageRecoveryLink
from src.schemas.runtime_binding import RuntimeBinding, RuntimeCheckpointSource
from src.schemas.session import ExecutionRequest
from src.schemas.semantic_input import PreparedSemanticInput


logger = logging.getLogger(__name__)
MESSAGE_EXECUTIONS = frozenset({"message", "message_recover", "manual_resume"})


def _reject(reason):
    raise FrameworkMessageStageRecoveryRequired(reason)


def _expired(row):
    return (row["operation"] in MESSAGE_EXECUTIONS and row["status"] == "recovery_required"
        and row["error_code"] == "execution_owner_expired" and bool(row["attempt_id"])
        and not row["interrupt_requested"])


def _pending_model_purpose_is_bound(call, pending_read, *, checkpoint_calls=()):
    if call.intent.purpose == "agent":
        return True
    selected = pending_read.completed_model_call if pending_read is not None else None
    if (call.intent.purpose != "summary" or call.intent.branch_id != "root"
        or not call.intent.summary_source_message_ids or call.intent.summary_source_sha256 is None):
        return False
    # The reader proves the unique unsent reservation against the native task
    # and ledger. A checkpoint member alone never gives permission to send.
    if call.phase == "ready":
        return (pending_read is not None and selected is None and call == pending_read.ready_model_call
            and call.settled_response_id is None)
    return (call.phase == "completed"
        and (call.settled_response_id is not None if call == selected else call in checkpoint_calls))


def _exists(cur, table):
    cur.execute("SELECT to_regclass(%s) IS NOT NULL AS present", (table,))
    return cur.fetchone()["present"]


def _stage(cur, tasks, binding):
    if not _exists(cur, message_stage_table(tasks._settings)):
        _reject("Initial message admission store is unavailable")
    cur.execute(f"SELECT record FROM {message_stage_table(tasks._settings)} WHERE binding_id=%s FOR UPDATE",
        (binding.binding_id,))
    row = cur.fetchone()
    if row is None:
        _reject("Initial message admission is missing")
    return validate_message_stage(row["record"])


def _same_input(stage, origin, row, binding):
    names = ("session_id", "turn_id", "project_id", "request_id", "trace_id", "run_id", "run_item_id",
        "root_trace_id", "input_hash", "input_payload", "user_message_id", "runtime_binding")
    if (origin is None or origin["operation"] != "message" or origin["id"] != stage.task_id
        or origin["runtime_binding"] != binding.model_dump(mode="json")
        or origin["input_hash"] != stage.input_sha256 or origin["user_message_id"] != stage.user_message_id
        or any(row[name] != origin[name] for name in names)):
        _reject("Message recovery differs from its admitted input")


def _require_recoverable_turn(cur, tasks, session, binding, stage, origin, *, pause_finalizing=False,
                              pause_asset_gap=False):
    if stage.phase not in {"submitted", "orchestrating", "orchestrated", "runtime_submitted", "projected"}:
        _reject("Message phase has no admitted continuation; its result requires reconciliation")
    if (session["project_id"] != origin["project_id"] or session["id"] != binding.session_id
        or origin["turn_id"] != binding.turn_id or stage.binding_id != binding.binding_id):
        _reject("Message recovery Session or project changed")
    metadata = session["metadata"] or {}
    if (metadata.get("control") or {}).get("last_interrupt_binding_id") == binding.binding_id:
        _reject("Message recovery cannot replace a pending or explicitly interrupted Turn")
    pending = metadata.get("pending_turn")
    if pending:
        from src.runtime.framework_message_stages import require_pause_resume_link

        permitted = pause_finalizing or pause_asset_gap or any(link.resume_phase == "pause_finalizing" for link in stage.recoveries)
        producer_id = ((stage.source_manifest or {}).get("runtime_result_asset") or {}).get("task_id")
        if producer_id is None and pause_asset_gap and stage.pause_resumes:
            producer_id = stage.pause_resumes[-1].task_id
        if not permitted or stage.schema_version < 35 or not any(link.task_id == producer_id for link in stage.pause_resumes):
            _reject("Message recovery cannot replace a pending or explicitly interrupted Turn")
        cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s", (producer_id,))
        producer = cur.fetchone()
        if producer is None:
            _reject("Pause finalization has no original resume task")
        intent = require_pause_resume_link(stage, producer).intent
        cur.execute(f"SELECT * FROM {tasks._settings.database.postgres_snapshot_table} WHERE id=%s AND session_id=%s",
            (intent.snapshot_id, binding.session_id))
        paused = cur.fetchone()
        pause = intent.native_pause.model_dump(mode="json")
        if (not isinstance(pending, dict) or pending.get("turn_id") != binding.turn_id
            or pending.get("native_pause") != pause
            or (pending.get("context_bundle") or {}).get("runtime_binding") != binding.model_dump(mode="json")
            or paused is None or paused["stage"] != "paused" or paused["version"] != intent.snapshot_version
            or ((paused["graph_state"] or {}).get("context_bundle") or {}).get("runtime_binding") != binding.model_dump(mode="json")
            or ((paused["graph_state"] or {}).get("pending_turn") or {}).get("turn_id") != binding.turn_id
            or ((paused["graph_state"] or {}).get("pending_turn") or {}).get("native_pause") != pause):
            _reject("Pause finalization pending Turn differs from its original checkpoint")
    cur.execute(f"SELECT id FROM {tasks._tasks} WHERE session_id=%s AND "
        "((turn_id=%s AND interrupt_requested) OR (turn_id<>%s AND sequence>%s AND attempt_id IS NOT NULL)) LIMIT 1",
        (binding.session_id, binding.turn_id, binding.turn_id, origin["sequence"]))
    if cur.fetchone() is not None:
        _reject("Message Turn was interrupted or a later input already acquired execution")


def _recoverable(cur, tasks, session, binding, stage, origin, *, finalizing=False, pause_finalizing=False,
                 pause_asset_gap=False, pending_read=None):
    _require_recoverable_turn(cur, tasks, session, binding, stage, origin,
        pause_finalizing=pause_finalizing, pause_asset_gap=pause_asset_gap)
    metadata = session["metadata"] or {}
    ledger = PostgresFrameworkModelCalls(tasks._settings)
    if not _exists(cur, ledger.budgets_table) or not _exists(cur, ledger.calls_table):
        _reject("Initial message model admission store is unavailable")
    try:
        budget = ledger._policy(cur, binding.binding_id)
    except FrameworkModelBudgetMissing:
        _reject("Initial message model budget is unavailable")
    if tasks._v2_input_hash(origin["input_payload"], binding, budget) != stage.input_sha256:
        _reject("Message recovery budget or input digest differs from admission")
    try:
        snapshot = ledger._snapshot(cur, binding)
    except FrameworkModelRecoveryRequired as exc:
        raise FrameworkMessageStageRecoveryRequired("Message model facts require reconciliation") from exc
    proof = {"resume_phase": stage.phase}
    native_pending = pending_read is not None
    if native_pending:
        from src.runtime.framework_application_projection import COMMIT_KEY
        from src.runtime.framework_runtime_results import RESULT_KEY
        from src.runtime.framework_message_pending_reader import (
            FrameworkPausedSubagentOriginalRead, pending_recovery_digest_version, pending_recovery_sha256,
        )

        manifest = stage.source_manifest or {}
        if (stage.phase != "runtime_submitted" or origin["operation"] != "message"
            or RESULT_KEY in manifest or COMMIT_KEY in manifest or stage.execution_request is None
            or not stage.execution_sha256 or approval_value_hash(stage.execution_request) != stage.execution_sha256):
            _reject("Ordinary native continuation has no original unprojected execution request")
        request = ExecutionRequest.model_validate(stage.execution_request)
        if (request.runtime_binding != binding or request.session_id != binding.session_id
            or request.turn_id != binding.turn_id or pending_read.source.binding != binding):
            _reject("Ordinary native continuation differs from its frozen GraphInput or request")
        pause_digest = _require_frozen_sources(cur, tasks, session, stage, pause_origin=origin)
        if any(link.resume_phase == "native_continuing" and link.pause_request_sha256 != pause_digest
               for link in stage.recoveries):
            _reject("Native continuation pause audit changed since original admission")
        if pause_digest is not None:
            proof["pause_request_sha256"] = pause_digest
        if isinstance(pending_read, FrameworkPausedSubagentOriginalRead):
            from src.application.models.framework_model_budget_projection import model_call_records_sha256
            from src.runtime.framework_message_pending_reader import require_child_pause_admissions

            require_child_pause_admissions(pending_read, stage)
            domain = pending_read.domain_originals or {}
            pause = domain.get("native_pause_result", {}).get("metadata", {}).get("native_pause", {})
            native = pending_read.root_native_read
            model_hash = model_call_records_sha256(snapshot)
            if (not pause_digest or pause.get("schema_version") != 3 or pause.get("reason") != origin["pause_reason"]
                or pause.get("turn_id") != binding.turn_id or pending_read.source.task_id != origin["id"]
                or domain.get("graph_input_sha256") != (manifest.get("graph_input_asset") or {}).get("asset_sha256")
                or domain.get("stage_source_sha256") != stage.source_sha256
                or domain.get("model_calls_sha256") != model_hash or domain.get("model_budget") != snapshot.model_dump(mode="json")
                or any(call.phase != "completed" for call in snapshot.calls)):
                _reject("Paused child projection differs from its original pause, graph or settled budget")
        else:
            from src.application.models.framework_model_budget_projection import read_model_budget_material

            native = pending_read.native_read
            model_hash = pending_read.model_calls_sha256
            if (pending_read.graph_input_asset.runtime_preparation.identity.binding != binding
                or manifest.get("graph_input_asset") != pending_read.graph_input_asset.model_dump(mode="json")):
                _reject("Ordinary native continuation differs from its frozen GraphInput or request")
            checkpoint = read_model_budget_material(binding,
                pending_read.checkpoint_event_prefix.root_model_budget_material)
            if any((call.phase != "completed" and call != pending_read.ready_model_call) or call.intent.position_version != 1
                or call.intent.branch_id != "root"
                or not _pending_model_purpose_is_bound(call, pending_read, checkpoint_calls=checkpoint.calls)
                for call in snapshot.calls):
                _reject("Ordinary native continuation has unresolved model attempts")
            # Strict lineage readers defer this new selection before claim.
            # Retain the original graph's submission-source format.
            ready = pending_read.ready_model_call
            if ready is not None and ready.intent.purpose == "summary":
                proof["pending_summary_attempt_id"] = ready.intent.attempt_id
        digest_version = pending_recovery_digest_version(pending_read)
        proof.update(resume_phase="native_continuing", source_sha256=stage.source_sha256,
            execution_sha256=stage.execution_sha256, model_calls_sha256=model_hash,
            pending_sha256=pending_recovery_sha256(pending_read, version=digest_version),
            pending_sha256_version=digest_version,
            native_pending_proof=native.proof.model_dump(mode="json"))
        proof["native_event_references"] = [item.model_dump(mode="json") for item in pending_read.event_references]
        if digest_version in {4, 5, 6, 7, 8} or pending_read.source.task_id != stage.task_id:
            proof["pending_source"] = pending_read.source
    if stage.phase == "submitted":
        if snapshot.calls:
            _reject("Submitted message has model execution facts")
    elif stage.phase == "orchestrating":
        _require_frozen_sources(cur, tasks, session, stage)
        prepared_model_call(stage, binding, snapshot)
        proof.update(source_sha256=stage.source_sha256,
            model_calls_sha256=approval_value_hash([call.model_dump(mode="json") for call in snapshot.calls]))
    elif stage.phase == "orchestrated":
        _require_frozen_sources(cur, tasks, session, stage)
        request = ExecutionRequest.model_validate(stage.execution_request)
        if (request.runtime_binding != binding or request.session_id != binding.session_id
            or request.turn_id != binding.turn_id):
            _reject("Frozen execution request differs from its original binding")
        if any(call.phase != "completed" or call.intent.position_version != 1
            or call.intent.branch_id != "root" or call.intent.purpose != "agent" for call in snapshot.calls):
            _reject("Frozen orchestration has unresolved model attempts")
        proof.update(source_sha256=stage.source_sha256, execution_sha256=stage.execution_sha256,
            model_calls_sha256=approval_value_hash([call.model_dump(mode="json") for call in snapshot.calls]))
    application_commit = None
    runtime_result = None
    if stage.phase in {"runtime_submitted", "projected"} and not native_pending:
        # Finalization changes messages and metadata. A1 validates a completed
        # transaction; A2 validates original inputs and existing parts instead
        # of the pre-runtime Session. Neither branch invokes the graph.
        from src.runtime.framework_application_projection import require_application_commit

        request = ExecutionRequest.model_validate(stage.execution_request)
        if (request.runtime_binding != binding or request.session_id != binding.session_id
            or request.turn_id != binding.turn_id):
            _reject("Runtime submission request differs from its original binding")
        from src.runtime.framework_application_projection import COMMIT_KEY
        if stage.phase == "projected":
            from src.runtime.framework_application_projection import application_source_manifest

            application_commit = require_application_commit(cur, tasks._settings, session, binding, stage)
            reference = application_commit.output_message_id or application_commit.snapshot_id
            if stage.result_reference != reference:
                _reject("Projected message differs from its committed application reference")
            # Derived post-commit execution receipts may advance the stage
            # after a settlement successor is admitted.  The continuation
            # proof must bind the immutable application scope, not that
            # mutable Memory execution detail.
            proof.update(resume_phase="settling",
                source_sha256=approval_value_hash(application_source_manifest(stage.source_manifest)),
                execution_sha256=stage.execution_sha256, result_reference=reference,
                result_sha256=approval_value_hash(application_commit.model_dump(mode="json")),
                model_calls_sha256=approval_value_hash([call.model_dump(mode="json") for call in snapshot.calls]))
        elif finalizing or COMMIT_KEY not in (stage.source_manifest or {}):
            from src.runtime.framework_runtime_results import RESULT_KEY, validate_runtime_result_binding
            from src.runtime.framework_finalization_projection import require_partial_finalization

            raw = (stage.source_manifest or {}).get(RESULT_KEY)
            if raw is None:
                _reject("Runtime submission has no original result or application commit proof")
            runtime_result = validate_runtime_result_binding(cur, tasks._settings, binding, stage, origin, raw)
            # Original result/source remain stable as the finalizer adds part
            # receipts and then the application commit. Never hash that evolving
            # manifest into the immutable successor proof.
            if COMMIT_KEY in (stage.source_manifest or {}):
                application_commit = require_application_commit(cur, tasks._settings, session, binding, stage)
            else:
                require_partial_finalization(cur, tasks._settings, metadata, stage, runtime_result)
            proof.update(resume_phase="finalizing", source_sha256=runtime_result.source_sha256,
                execution_sha256=stage.execution_sha256, result_reference=runtime_result.runtime_result.snapshot.id,
                result_sha256=runtime_result.asset_sha256,
                model_calls_sha256=approval_value_hash([call.model_dump(mode="json") for call in snapshot.calls]))
        else:
            from src.runtime.framework_application_projection import application_source_manifest

            application_commit = require_application_commit(cur, tasks._settings, session, binding, stage)
            # The stage may still be ``runtime_submitted`` while a worker is
            # killed after the application transaction (including the first
            # post-commit Memory row) has committed.  Memory execution
            # receipts are mutable derived state, so they must not enter the
            # continuation proof.  Bind the successor to the immutable
            # application scope and the committed output identity instead.
            proof.update(source_sha256=approval_value_hash(application_source_manifest(stage.source_manifest)),
                execution_sha256=stage.execution_sha256,
                model_calls_sha256=approval_value_hash([call.model_dump(mode="json") for call in snapshot.calls]),
                result_reference=application_commit.output_message_id or application_commit.snapshot_id,
                result_sha256=approval_value_hash(application_commit.model_dump(mode="json")))
    cur.execute(f"SELECT role,content,metadata FROM {tasks._settings.database.postgres_message_table} "
        "WHERE id=%s AND session_id=%s", (stage.user_message_id, binding.session_id))
    message = cur.fetchone()
    if (message is None or message["role"] != "user" or message["content"] != origin["input_payload"].get("content", "").strip()
        or message["metadata"].get("turn_id") != binding.turn_id):
        _reject("Admitted user message is missing or changed")
    # These are contradictions to the causal submitted-stage proof, not a
    # substitute for that proof. Optional stores may not have been set up yet.
    candidates = [(sql.Identifier(tasks._settings.database.postgres_tool_job_table).as_string(),
        "session_id=%s AND turn_id=%s", (binding.session_id, binding.turn_id))]
    prefix = binding.checkpoint_namespace + "|"
    for name in ("checkpoints", "checkpoint_writes"):
        candidates.append((sql.Identifier(tasks._settings.deep_agents.checkpoint_schema, name).as_string(),
            "thread_id=%s AND (checkpoint_ns=%s OR left(checkpoint_ns,length(%s))=%s)",
            (binding.thread_id, binding.checkpoint_namespace, prefix, prefix)))
    if application_commit is None and runtime_result is None and not native_pending:
        for table, where, parameters in candidates:
            if _exists(cur, table):
                cur.execute(f"SELECT 1 FROM {table} WHERE {where} LIMIT 1", parameters)
                if cur.fetchone() is not None:
                    _reject("Pre-runtime message has tool or checkpoint execution facts")
    return budget, proof


def _require_pause_resume_recovery_lineage(stage, predecessor, recovery_link):
    """Bind a finalizer/settlement successor to the exact pause producer.

    The pause continuation is a side branch of the message stage. Its
    ``message_recover`` successor therefore cannot use the ordinary recovery
    predecessor chain as a substitute for the expired manual-resume attempt.
    """
    from src.runtime.framework_message_stages import require_pause_resume_recovery_position

    if (recovery_link.resume_phase == "pause_finalizing" and stage.phase not in {"runtime_submitted", "projected"}
        or recovery_link.resume_phase != "pause_finalizing" and stage.phase != "projected"):
        _reject("Pause resume settlement requires a projected application result")
    previous_task_id = (stage.recoveries[-2].task_id
        if len(stage.recoveries) > 1 else stage.task_id)
    pause_link = require_pause_resume_recovery_position(stage, predecessor, message_predecessor_id=previous_task_id)
    if (pause_link.owner_attempt_id != predecessor["attempt_id"]
        or recovery_link.predecessor_task_id != predecessor["id"]
        or recovery_link.predecessor_attempt_id != predecessor["attempt_id"]
        or recovery_link.predecessor_owner_epoch != pause_link.owner_epoch):
        _reject("Pause resume settlement differs from its projected owner lineage")
    return pause_link


def prepared_model_call(stage, binding, snapshot):
    """Prove which single semantic request may be sent or read, never infer a retry."""
    from src.application.models.framework_model_call_policy import canonical_model_input, dto_call_contract
    from src.runtime.framework_orchestration_artifact import require_orchestration_artifact

    manifest = stage.source_manifest or {}
    try:
        require_orchestration_artifact(manifest.get("orchestration_artifact"))
        prepared = PreparedSemanticInput.model_validate(manifest.get("semantic_input"))
        if prepared.request is None:
            if snapshot.calls:
                _reject("Saved semantic skip has model execution facts")
            return prepared, None
        if prepared.invocation_parameters is None:
            _reject("Semantic recovery is missing its frozen invocation contract")
        context = prepared.request.trace_context
        if context.get("logical_call_id") != "input_orchestration:semantic_intent:v1":
            _reject("Semantic recovery has no admitted request position")
        fingerprint = hashlib.sha256(canonical_model_input(prepared.invocation_parameters)).hexdigest()
        options = {"transport_options": prepared.transport_options.model_dump(mode="json"),
            "streaming": False, "langchain_adapter": prepared.runtime_parameters["langchain_model_adapter_enabled"]}
        envelope, logical = dto_call_contract(binding, fingerprint, prepared.request, options)
        if not snapshot.calls:
            return prepared, None
        if len(snapshot.calls) != 1:
            _reject("Pre-graph orchestration has more than its single semantic request")
        call, = snapshot.calls
        intent = call.intent
        owners = {(stage.current_task_id, stage.owner_attempt_id, stage.owner_epoch),
            *((link.predecessor_task_id, link.predecessor_attempt_id, link.predecessor_owner_epoch)
                for link in stage.recoveries)}
        if ((call.owner_task_id, call.owner_attempt_id, call.owner_epoch) not in owners
            or intent.position_version != 1 or intent.logical_call_id != logical or intent.branch_id != "root"
            or intent.purpose != "agent" or intent.parent_branch_id is not None or intent.retry_of_attempt_id is not None
            or intent.model_key != prepared.model_key or intent.model_config_fingerprint != fingerprint
            or intent.transport != prepared.invocation_parameters["transport"]
            or intent.reserved_input_tokens != len(envelope) + 1024
            or intent.reserved_output_tokens != prepared.invocation_parameters["max_output_tokens"]
            or intent.request_sha256 != hashlib.sha256(envelope).hexdigest()):
            _reject("Semantic model facts differ from the original prepared request")
        if call.phase == "ready":
            PostgresFrameworkModelCalls._require_unsent_reservation(call)
        elif call.phase != "completed" or call.settled_response_id is None:
            _reject("Semantic request has an unknown or unbound result; reconcile without resending")
        return prepared, call
    except (ValueError, KeyError, FrameworkModelRecoveryRequired) as exc:
        raise FrameworkMessageStageRecoveryRequired("Frozen semantic input or artifact requires reconciliation") from exc


def _runtime_session(cur, tasks, session):
    from src.runtime.postgres_session_store import _session_with_message_rows

    cur.execute(f"SELECT * FROM {tasks._settings.database.postgres_message_table} "
        "WHERE session_id=%s ORDER BY created_at ASC, message_sequence ASC", (session["id"],))
    return _session_with_message_rows(session, cur.fetchall())


def pause_source_transition(cur, tasks, session, task, control):
    """Bind both complete input hashes to the existing transactional pause audit."""
    current = _runtime_session(cur, tasks, session)
    updated = replace(current, metadata={**current.metadata,
        "control": {**(current.metadata.get("control") or {}), **control}})
    return {"before_sha256": message_runtime_source_hash(current, task["user_message_id"]),
        "after_sha256": message_runtime_source_hash(updated, task["user_message_id"])}


def _pause_audit(cur, tasks, stage, origin):
    cur.execute(f"SELECT payload FROM {tasks._settings.database.postgres_event_table} "
        "WHERE session_id=%s AND type='runtime.pause_requested' AND payload->>'task_id'=%s",
        (origin["session_id"], origin["id"]))
    events = cur.fetchall()
    event = events[0]["payload"] if len(events) == 1 else {}
    if (event.get("binding_id") != stage.binding_id or event.get("turn_id") != origin["turn_id"]
        or not isinstance(event.get("_harness_context"), dict)
        or event["_harness_context"].get("attempt_id") != origin["attempt_id"]
        or event.get("owner_revoked") is not False or event.get("reason") != origin["pause_reason"]):
        _reject("Message pause audit differs from its admitted request")
    return event


def require_paused_message_lineage(cur, tasks, stage, predecessor, binding, pause):
    """Resolve the active message chain separately from subsequent manual invocations."""
    if stage.current_task_id == stage.task_id:
        if predecessor["operation"] == "message_recover":
            _reject("Paused recovery has no message successor")
        return
    link = stage.recoveries[-1]
    producer_id = stage.pause_resumes[0].predecessor_task_id if stage.pause_resumes else predecessor["id"]
    if (producer_id != link.task_id or not link.pause_request_sha256
        or (stage.pause_resumes and stage.pause_resumes[-1].task_id != predecessor["id"])
        or link.resume_phase != "native_continuing"):
        _reject("Paused recovery has no admitted pause request")
    cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR SHARE", (stage.task_id,))
    origin = cur.fetchone()
    cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR SHARE", (producer_id,))
    producer = cur.fetchone()
    if (origin is None or not _expired(origin) or not origin["pause_requested"]
        or producer is None or producer["operation"] != "message_recover" or producer["status"] != "paused"
        or not producer["pause_requested"] or producer["pause_reason"] != origin["pause_reason"]
        or producer["reference_id"] != stage.task_id or producer["parent_task_id"] != link.predecessor_task_id
        or (not stage.pause_resumes and (pause.reason != origin["pause_reason"]
            or producer["attempt_id"] != stage.owner_attempt_id))
        or approval_value_hash(_pause_audit(cur, tasks, stage, origin)) != link.pause_request_sha256):
        _reject("Paused message recovery differs from its original owner or request")
    _same_input(stage, origin, producer, binding)


def _require_frozen_sources(cur, tasks, session, stage, *, pause_origin=None):
    manifest = stage.source_manifest or {}
    if not manifest.get("runtime_source_sha256") or not manifest.get("mode_registry_sha256"):
        _reject("Frozen orchestration is missing runtime source admission")
    current = _runtime_session(cur, tasks, session)
    actual = message_runtime_source_hash(current, stage.user_message_id)
    expected = (manifest["submission_source"]["after_sha256"] if "submission_source" in manifest
        else manifest["runtime_source_sha256"])
    if pause_origin is not None and pause_origin["pause_requested"]:
        event = _pause_audit(cur, tasks, stage, pause_origin)
        control = current.metadata.get("control") or {}
        if (control.get("last_pause_reason") != pause_origin["pause_reason"]
            or control.get("last_control_source") != event.get("source")
            or event.get("runtime_source_transition") != {
                "before_sha256": expected, "after_sha256": actual}):
            _reject("Frozen message pause differs from its original source transition")
        return approval_value_hash(event)
    elif actual != expected:
        _reject("Frozen message runtime sources changed")


def require_message_recovery_claim(cur, tasks, session, binding, row, owner):
    stage = _stage(cur, tasks, binding)
    if row["operation"] != "message_recover" or stage.current_task_id != row["id"] or not stage.recoveries:
        _reject("Message successor has no current admission proof")
    link = stage.recoveries[-1]
    cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (stage.task_id,))
    origin = cur.fetchone()
    _same_input(stage, origin, row, binding)
    cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (link.predecessor_task_id,))
    predecessor = cur.fetchone()
    if (predecessor is None or not _expired(predecessor) or predecessor["attempt_id"] != link.predecessor_attempt_id
        or row["parent_task_id"] != predecessor["id"] or row["reference_id"] != stage.task_id):
        _reject("Message predecessor no longer matches its expired attempt")
    pause_predecessor = predecessor["operation"] == "manual_resume"
    if pause_predecessor:
        if link.resume_phase not in {"settlement_only", "pause_finalizing"}:
            _reject("Pause resume successor has no settlement proof")
        _require_pause_resume_recovery_lineage(stage, predecessor, link)
    else:
        _same_input(stage, origin, predecessor, binding)
    if (owner["task_id"] not in {predecessor["id"], row["id"]}
        or (owner["task_id"] == predecessor["id"] and (owner["attempt_id"] != predecessor["attempt_id"]
            or owner["owner_epoch"] != link.predecessor_owner_epoch))):
        _reject("Message recovery execution owner changed")
    pending_read = None
    if link.resume_phase == "native_continuing":
        if (row["pause_requested"], row["pause_reason"] or "") != (origin["pause_requested"], origin["pause_reason"] or ""):
            _reject("Native continuation differs from its original pause request")
        if predecessor["operation"] != "message" and stage.schema_version < 49:
            _reject("Native continuation predecessor is not the original message")
        from src.runtime.framework_message_pending_reader import (
            pending_recovery_sha256_matches, read_pending_message_in_transaction,
        )

        source_task_id = link.pending_source.task_id if link.pending_source is not None else origin["id"]
        pending_read = read_pending_message_in_transaction(cur, tasks, binding, source_task_id,
            link.native_pending_proof, allow_recovery_predecessor=True,
            verify_external_objects=stage.schema_version >= 48)
        if not pending_recovery_sha256_matches(pending_read, link, stage_schema_version=stage.schema_version):
            _reject("Native pending source changed after successor admission")
    budget, proof = _recoverable(cur, tasks, session, binding, stage, origin,
        finalizing=link.resume_phase in {"finalizing", "pause_finalizing"}, pending_read=pending_read)
    settlement_only = link.resume_phase == "settlement_only"
    if settlement_only:
        proof["resume_phase"] = "settlement_only"
    elif link.resume_phase == "pause_finalizing":
        proof["resume_phase"] = "pause_finalizing"
    if link.resume_phase == "native_continuing":
        if link.pause_request_sha256 != proof.get("pause_request_sha256"):
            _reject("Native continuation pause audit changed")
        # The saved hash was checked against the exact format above. Retain its
        # wire form while comparing the other frozen recovery facts.
        proof["pending_sha256"] = link.pending_sha256
        proof["pending_sha256_version"] = link.pending_sha256_version
        proof["model_calls_sha256"] = link.model_calls_sha256
        if link.native_event_references is None:
            proof.pop("native_event_references", None)
    mismatches = [key for key, value in proof.items() if getattr(link, key) != value]
    if mismatches:
        logger.warning("framework_message_recovery_proof_drift", extra={
            "task_id": row["id"], "binding_id": binding.binding_id,
            "resume_phase": link.resume_phase, "fields": ",".join(mismatches),
            "link_source_sha256": getattr(link, "source_sha256", None),
            "current_source_sha256": proof.get("source_sha256"),
        })
        _reject("Message successor no longer matches its frozen continuation proof: "
            + ",".join(mismatches) + " (source_sha256="
            + str(proof.get("source_sha256")) + ", link_source_sha256="
            + str(getattr(link, "source_sha256", None)) + ")")
    if approval_value_hash(budget.model_dump(mode="json")) != link.budget_sha256:
        _reject("Message successor no longer matches its admitted budget")
    return stage


def require_projected_settlement(cur, tasks, session, row, owner, stage):
    """Only the task finish transaction may consume a projected result.

    No upstream counterpart (checked: existing task finish, A1 commit reader,
    message_recover admission, v4 §10.1 A2-3): projected is an application ACK,
    not permission to invoke the graph or adopt finalizer write ownership.
    Keep the original stage and failed attempts unchanged.
    """
    from src.runtime.framework_application_projection import require_application_commit

    if stage.phase != "projected" or stage.current_task_id != row["id"]:
        _reject("Projected settlement has no current task admission")
    cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (stage.task_id,))
    origin = cur.fetchone()
    _same_input(stage, origin, row, owner.binding)
    _require_recoverable_turn(cur, tasks, session, owner.binding, stage, origin)
    if stage.recoveries and stage.recoveries[-1].resume_phase in {"settling", "settlement_only"}:
        require_message_recovery_claim(cur, tasks, session, owner.binding, row,
            {"task_id": owner.task_id, "attempt_id": owner.attempt_id, "owner_epoch": owner.owner_epoch})
    else:
        _recoverable(cur, tasks, session, owner.binding, stage, origin)
    commit = require_application_commit(cur, tasks._settings, session, owner.binding, stage)
    if stage.result_reference != (commit.output_message_id or commit.snapshot_id):
        _reject("Projected settlement result reference changed")
    return commit


def require_projected_pause_resume_settlement(cur, tasks, session, row, owner, stage):
    """Consume only the commit already projected by the current pause owner."""
    from src.runtime.framework_application_projection import require_application_commit
    from src.runtime.framework_message_stages import require_pause_resume_link

    if stage.phase != "projected":
        _reject("Pause resume completion requires a projected application result")
    link = require_pause_resume_link(stage, row)
    if ((link.task_id, link.owner_attempt_id, link.owner_epoch)
        != (owner.task_id, owner.attempt_id, owner.owner_epoch)
        or row["status"] != "running"):
        _reject("Projected pause resume settlement differs from its current execution owner")
    commit = require_application_commit(cur, tasks._settings, session, owner.binding, stage)
    if ((commit.task_id, commit.attempt_id, commit.owner_epoch)
        != (owner.task_id, owner.attempt_id, owner.owner_epoch)
        or stage.result_reference != (commit.output_message_id or commit.snapshot_id)):
        _reject("Projected pause resume result reference or owner changed")
    return commit


class FrameworkMessageRecovery:
    def __init__(self, tasks):
        self._tasks, self._settings = tasks, tasks._settings

    async def ensure(self, task_id, *, native_reader=None):
        original = None
        reading_original = False
        try:
            result = await asyncio.to_thread(self._ensure, task_id, inspect_original=native_reader is not None)
            if isinstance(result, RuntimeCheckpointSource):
                reading_original = True
                from src.runtime.framework_message_pending_reader import read_pending_message

                try:
                    original = await read_pending_message(self._tasks, result.binding, result.task_id,
                        native_reader=native_reader, allow_recovery_predecessor=result.task_id != task_id)
                except FrameworkMessageStageRecoveryRequired:
                    # The pending reader admits explicit settled root tools
                    # or model gaps. Preserve the established strict terminal
                    # reader for checkpoints that have already completed.
                    from src.runtime.framework_runtime_results import FrameworkRuntimeResults

                    original = await FrameworkRuntimeResults(self._tasks).read_completed_message(
                        result.binding, task_id, native_reader=native_reader)
                    await asyncio.to_thread(original.verify_tool_objects, self._settings)
                from src.runtime.framework_message_pending_reader import FrameworkPausedSubagentOriginalRead

                if isinstance(original, FrameworkPausedSubagentOriginalRead) and not (
                    original.domain_originals or {}).get("native_pause_result"):
                    logger.info("framework_message_recovery_not_admitted", extra={
                        "task_id": task_id, "binding_id": result.binding.binding_id,
                        "recovery_source": "message_recovery",
                        "recovery_reason": "paused_subagent_digest_not_admitted"})
                    return None
                result = await asyncio.to_thread(self._ensure, task_id, original=original)
        except (FrameworkMessageStageRecoveryRequired, ValidationError) as exc:
            # Another admission can commit while a source-only reader is in
            # flight. Re-read only its durable existing link; this path may
            # never seal, retry native I/O, or create a different successor.
            result = (await asyncio.to_thread(self._ensure, task_id, existing_only=True)
                if reading_original else None)
            if result is None:
                logger.info("framework_message_recovery_not_admitted", extra={"task_id": task_id,
                    "recovery_source": "message_recovery", "error_type": type(exc).__name__,
                    "recovery_reason": "native_original_rejected" if reading_original else "predecessor_rejected",
                    "reason": str(exc) if isinstance(exc, FrameworkMessageStageRecoveryRequired) else type(exc).__name__})
                return None
        if result is not None:
            logger.info("framework_message_recovery_admitted", extra={"predecessor_task_id": task_id,
                "task_id": result.id, "binding_id": result.runtime_binding.binding_id,
                "original_result_read": original is not None})
        return result

    def _seal_original(self, cur, binding, stage, predecessor, owner, original):
        """Admission locks, not the read object, authorize this immutable seal.

        No upstream counterpart (checked: existing message-recovery admission,
        _freeze_runtime_result live-owner/admission contract, v4 §8.1/§9.4):
        the inactive original owner cannot mint a token or write again. The
        control plane may seal only while it still holds that exact expired
        owner and Session, revalidates all originals, and publishes the narrow
        finalizer successor in this same transaction. No graph rights transfer.
        """
        from src.runtime.framework_message_result_reader import read_terminal_message_originals
        from src.runtime.framework_runtime_results import _freeze_runtime_result

        current = read_terminal_message_originals(cur, self._tasks, binding, predecessor["id"])
        if current != original.originals:
            _reject("Original message materials changed before admission sealing")
        source, prepared = original.source, original.graph_input_asset
        cur.execute("SELECT clock_timestamp() AS now")
        now = cur.fetchone()["now"]
        if ((source.task_id, source.attempt_id, source.owner_epoch)
            != (predecessor["id"], predecessor["attempt_id"], owner["owner_epoch"])
            or source.worker_id != owner["worker_id"] or owner["execution_state"] != "recovery_required"
            or owner["expires_at"] is None or owner["expires_at"] > now
            or prepared.feature_flags.get("result_projection_version") != 1
            or original.verification_results is None):
            _reject("Original message lacks its deterministic result preparation")
        if original.completion is None:
            from src.runtime.framework_event_completion import seal_reconstructed_event_log
            from src.runtime.framework_message_result_reader import project_original_message_result

            if original.native_read is None or original.native_read.checkpoint_event_prefix is None:
                _reject("Original message lacks its exact native read material")
            read = seal_reconstructed_event_log(cur, self._tasks, source, prepared, original.native_read,
                current[-1], original.runtime_result.state["event_log"])
            projected, verifications = project_original_message_result(prepared, source, read, original.native_read,
                current[-2])
            if projected != original.runtime_result or verifications != original.verification_results:
                _reject("Original message projection changed before admission sealing")
        initial = prepared.runtime_preparation
        _freeze_runtime_result(cur, self._settings, binding, stage, predecessor,
            owner_epoch=source.owner_epoch, result=original.runtime_result.model_dump(mode="json"),
            assistant_message_id=initial.identity.assistant_message_id,
            user_message=initial.initial_state["user_message"],
            verifications=[item.model_dump(mode="json") for item in original.verification_results])

    def _ensure_pause_resume_recovery(self, cur, session, binding, predecessor, owner, stage,
                                        existing, *, existing_only=False, inspect_original=False, original=None):
        """Publish only finalization or settlement for the original pause result."""
        from src.runtime.framework_message_stages import require_pause_resume_link, require_pause_resume_recovery_position

        if existing_only and existing is None:
            return None
        pause_link = require_pause_resume_link(stage, predecessor)
        if existing is not None:
            # A repeated delivery after the successor has been published may
            # observe the successor as the stage's current task. The durable
            # link itself is the idempotence proof; do not require the old
            # pause owner to regain the admission position.
            if not any(link.task_id == existing["id"]
                       and link.predecessor_task_id == predecessor["id"]
                       and link.predecessor_attempt_id == predecessor["attempt_id"]
                       and link.resume_phase in {"settlement_only", "pause_finalizing"} for link in stage.recoveries):
                _reject("Existing pause resume settlement has no matching stage proof")
            return self._tasks._record(existing)
        require_pause_resume_recovery_position(stage, predecessor, message_predecessor_id=stage.current_task_id)
        if (session["lease_active"] or owner["task_id"] != predecessor["id"]
            or owner["attempt_id"] != predecessor["attempt_id"]
            or owner["owner_epoch"] != pause_link.owner_epoch):
            _reject("Pause resume predecessor is no longer the inactive projected owner")

        cur.execute(f"SELECT * FROM {self._tasks._tasks} WHERE id=%s FOR UPDATE", (stage.task_id,))
        origin = cur.fetchone()
        if origin is None or origin["operation"] != "message":
            _reject("Pause resume settlement has no original message")
        from src.runtime.framework_application_projection import COMMIT_KEY, require_application_commit

        committed = COMMIT_KEY in (stage.source_manifest or {})
        if inspect_original and not committed and "runtime_result_asset" not in (stage.source_manifest or {}):
            _require_recoverable_turn(cur, self._tasks, session, binding, stage, origin,
                pause_finalizing=True, pause_asset_gap=True)
            return RuntimeCheckpointSource(binding=binding, task_id=predecessor["id"],
                attempt_id=predecessor["attempt_id"], owner_epoch=owner["owner_epoch"],
                worker_id=owner["worker_id"])
        if original is not None and not committed and "runtime_result_asset" not in (stage.source_manifest or {}):
            self._seal_original(cur, binding, stage, predecessor, owner, original)
            stage = _stage(cur, self._tasks, binding)
        ack_recovered = committed and stage.phase == "runtime_submitted"
        if committed:
            commit = require_application_commit(cur, self._settings, session, binding, stage)
            if ((commit.task_id, commit.attempt_id, commit.owner_epoch)
                != (predecessor["id"], pause_link.owner_attempt_id, pause_link.owner_epoch)):
                _reject("Pause resume settlement commit differs from its expired owner")
        if ack_recovered:
            # Admission holds the Session, expired owner and original stage
            # locks. Only acknowledge the already verified application commit;
            # publish this ACK and the existing settlement-only link atomically.
            # No application rows or execution-owner identities are rewritten.
            if stage.result_reference is not None:
                _reject("Pause resume unacknowledged stage already has a result reference")
            stage = validate_message_stage(stage.model_copy(update={
                "phase": "projected",
                "result_reference": commit.output_message_id or commit.snapshot_id,
            }).model_dump())
        if not committed:
            stage = stage.model_copy(update={"schema_version": max(35, stage.schema_version)})
        budget, proof = _recoverable(cur, self._tasks, session, binding, stage, origin,
            finalizing=not committed, pause_finalizing=not committed)
        proof["resume_phase"] = "settlement_only" if committed else "pause_finalizing"
        new_id = str(uuid5(NAMESPACE_URL, f"framework:message_recover:{predecessor['id']}:{predecessor['attempt_id']}"))
        command = AgentTaskCommandV2(task_id=new_id, operation="message_recover", runtime_binding=binding,
            reference_id=origin["id"], parent_task_id=predecessor["id"], **{name: origin[name] for name in
                ("session_id", "turn_id", "project_id", "request_id", "trace_id", "run_id", "run_item_id", "root_trace_id")})
        cur.execute(f"""INSERT INTO {self._tasks._tasks}
            (id,session_id,operation,turn_id,project_id,request_id,trace_id,run_id,run_item_id,
             idempotency_key,input_hash,input_payload,user_message_id,reference_id,parent_task_id,root_trace_id,runtime_binding)
            VALUES (%s,%s,'message_recover',%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s::jsonb) RETURNING *""",
            (new_id, binding.session_id, binding.turn_id, origin["project_id"], origin["request_id"], origin["trace_id"],
                origin["run_id"], origin["run_item_id"], self._tasks._idempotency_key("message_recover", new_id),
                origin["input_hash"], json.dumps(origin["input_payload"], ensure_ascii=False), origin["user_message_id"],
                origin["id"], predecessor["id"], origin["root_trace_id"], binding.model_dump_json()))
        created = cur.fetchone()
        cur.execute("SELECT clock_timestamp() AS now")
        now = cur.fetchone()["now"]
        link = FrameworkMessageRecoveryLink(task_id=new_id, predecessor_task_id=predecessor["id"],
            predecessor_attempt_id=predecessor["attempt_id"], predecessor_owner_epoch=owner["owner_epoch"],
            budget_sha256=approval_value_hash(budget.model_dump(mode="json")), admitted_at=now, **proof)
        updated = validate_message_stage(stage.model_copy(update={
            "schema_version": max(stage.schema_version, 34),
            "recoveries": [*stage.recoveries, link], "updated_at": now,
        }).model_dump())
        cur.execute(f"UPDATE {message_stage_table(self._settings)} SET record=%s::jsonb WHERE task_id=%s",
            (updated.model_dump_json(), origin["id"]))
        cur.execute(f"INSERT INTO {self._settings.database.postgres_task_outbox_table}(event_key,stream,payload) "
            "VALUES (%s,%s,%s::jsonb)", (f"agent_turn:{new_id}", self._settings.orchestration.agent_task_v2_stream,
                command.model_dump_json()))
        self._tasks._event(cur, created, "framework.message_recover_queued", {"origin_task_id": origin["id"],
            "predecessor_task_id": predecessor["id"], "predecessor_attempt_id": predecessor["attempt_id"],
            "binding_id": binding.binding_id, "resume_phase": proof["resume_phase"],
            "application_ack_recovered": ack_recovered,
            "result_reference": proof.get("result_reference")})
        return self._tasks._record(created)

    def _ensure(self, task_id, *, inspect_original=False, original=None, existing_only=False):
        tasks = self._tasks
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            cur.execute(f"SELECT session_id,runtime_binding FROM {tasks._tasks} WHERE id=%s", (task_id,))
            identity = cur.fetchone()
            if identity is None:
                raise KeyError(task_id)
            if identity["runtime_binding"] is None:
                return None
            binding = RuntimeBinding.model_validate(identity["runtime_binding"])
            session = tasks._lock_session(cur, identity["session_id"])
            owner = lock_owner_row(cur, self._settings, binding)
            cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (task_id,))
            predecessor = cur.fetchone()
            if not _expired(predecessor):
                logger.info("framework_message_recovery_not_admitted", extra={"task_id": task_id,
                    "recovery_source": "message_recovery", "recovery_reason": "predecessor_not_expired",
                    "task_status": predecessor["status"]})
                return None
            cur.execute(f"SELECT * FROM {tasks._tasks} WHERE operation='message_recover' AND parent_task_id=%s", (task_id,))
            existing = cur.fetchone()
            if existing_only and existing is None:
                return None
            stage = _stage(cur, tasks, binding)
            if predecessor["operation"] == "manual_resume":
                return self._ensure_pause_resume_recovery(cur, session, binding, predecessor, owner, stage,
                    existing, existing_only=existing_only, inspect_original=inspect_original, original=original)
            if existing is not None:
                if not any(link.task_id == existing["id"] and link.predecessor_task_id == task_id
                    and link.predecessor_attempt_id == predecessor["attempt_id"] for link in stage.recoveries):
                    _reject("Existing message successor has no matching stage proof")
                return tasks._record(existing)
            if (stage.current_task_id != task_id or session["lease_active"]
                or owner["task_id"] != task_id or owner["attempt_id"] != predecessor["attempt_id"]):
                logger.info("framework_message_recovery_predecessor_rejected", extra={"task_id": task_id,
                    "binding_id": binding.binding_id, "owner_epoch": owner["owner_epoch"],
                    "recovery_source": "message_recovery", "recovery_reason": "predecessor_not_inactive",
                    "recovery_phase": stage.phase, "task_status": predecessor["status"],
                    "authority_rejections": ",".join(name for name, mismatch in (
                        ("stage_task_mismatch", stage.current_task_id != task_id),
                        ("session_lease_active", session["lease_active"]),
                        ("owner_task_mismatch", owner["task_id"] != task_id),
                        ("owner_attempt_mismatch", owner["attempt_id"] != predecessor["attempt_id"])) if mismatch)})
                _reject("Message predecessor is no longer the inactive execution owner")
            cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (stage.task_id,))
            origin = cur.fetchone()
            _same_input(stage, origin, predecessor, binding)
            _require_recoverable_turn(cur, tasks, session, binding, stage, origin)
            pending_read = None
            if original is not None:
                from src.runtime.framework_message_pending_reader import FrameworkMessagePendingRead, FrameworkPausedSubagentOriginalRead

                if isinstance(original, (FrameworkMessagePendingRead, FrameworkPausedSubagentOriginalRead)):
                    from src.runtime.framework_message_pending_reader import (
                        pending_recovery_digest_version, pending_recovery_sha256,
                        read_pending_message_in_transaction,
                    )

                    native = (original.root_native_read if isinstance(original, FrameworkPausedSubagentOriginalRead)
                        else original.native_read)
                    pending_read = read_pending_message_in_transaction(cur, tasks, binding, original.source.task_id,
                        native.proof, allow_recovery_predecessor=original.source.task_id != task_id)
                    version = pending_recovery_digest_version(pending_read)
                    if (version != pending_recovery_digest_version(original)
                        or pending_recovery_sha256(pending_read, version=version) != pending_recovery_sha256(original, version=version)):
                        _reject("Ordinary pending source changed before recovery admission")
                    if predecessor["operation"] == "message_recover" and pending_read.source.task_id != task_id:
                        from src.runtime.framework_message_pending_reader import pending_recovery_sha256_matches

                        # _recoverable verifies every v8 prefix at its own boundary.
                        # Claim still requires exact equality to the latest signed read.
                        prior = stage.recoveries[-1]
                        if not (version == prior.pending_sha256_version == 8) and not pending_recovery_sha256_matches(
                            pending_read, prior, stage_schema_version=stage.schema_version):
                            _reject("Native pending checkpoint or original materials changed after prior admission")
                else:
                    self._seal_original(cur, binding, stage, predecessor, owner, original)
                stage = _stage(cur, tasks, binding)
            elif inspect_original and stage.phase == "runtime_submitted":
                from src.runtime.framework_runtime_results import RESULT_KEY
                from src.runtime.framework_application_projection import COMMIT_KEY

                if not {RESULT_KEY, COMMIT_KEY}.intersection(stage.source_manifest or {}):
                    if (predecessor["operation"] == "message_recover" and stage.recoveries
                        and stage.recoveries[-1].resume_phase == "native_continuing"):
                        from src.runtime.framework_event_completion import original_checkpoint_source

                        if stage.recoveries[-1].pending_source is not None:
                            return stage.recoveries[-1].pending_source
                        source_epoch = (stage.recoveries[0].predecessor_owner_epoch
                            if stage.schema_version >= 50 else stage.owner_epoch)
                        return original_checkpoint_source(cur, self._settings, binding, origin, source_epoch)
                    return RuntimeCheckpointSource(binding=binding, task_id=task_id,
                        attempt_id=predecessor["attempt_id"], owner_epoch=owner["owner_epoch"],
                        worker_id=owner["worker_id"])
            budget, proof = _recoverable(cur, tasks, session, binding, stage, origin,
                pending_read=pending_read)
            settlement_only = bool(stage.recoveries and stage.recoveries[-1].resume_phase == "settlement_only")
            if settlement_only:
                proof["resume_phase"] = "settlement_only"
            elif proof["resume_phase"] == "finalizing" and any(
                link.resume_phase == "pause_finalizing" for link in stage.recoveries):
                proof["resume_phase"] = "pause_finalizing"
            new_id = str(uuid5(NAMESPACE_URL, f"framework:message_recover:{task_id}:{predecessor['attempt_id']}"))
            command = AgentTaskCommandV2(task_id=new_id, operation="message_recover", runtime_binding=binding,
                reference_id=origin["id"], parent_task_id=task_id, **{name: origin[name] for name in
                    ("session_id", "turn_id", "project_id", "request_id", "trace_id", "run_id", "run_item_id", "root_trace_id")})
            inherit_pause = proof["resume_phase"] == "native_continuing" and origin["pause_requested"]
            cur.execute(f"""INSERT INTO {tasks._tasks}
                (id,session_id,operation,turn_id,project_id,request_id,trace_id,run_id,run_item_id,
                 idempotency_key,input_hash,input_payload,user_message_id,reference_id,parent_task_id,root_trace_id,runtime_binding,
                 pause_requested,pause_reason)
                VALUES (%s,%s,'message_recover',%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s::jsonb,%s,%s) RETURNING *""",
                (new_id, binding.session_id, binding.turn_id, origin["project_id"], origin["request_id"], origin["trace_id"],
                    origin["run_id"], origin["run_item_id"], tasks._idempotency_key("message_recover", new_id),
                    origin["input_hash"], json.dumps(origin["input_payload"], ensure_ascii=False), origin["user_message_id"],
                    origin["id"], task_id, origin["root_trace_id"], binding.model_dump_json(),
                    inherit_pause, origin["pause_reason"] if inherit_pause else None))
            created = cur.fetchone()
            cur.execute("SELECT clock_timestamp() AS now")
            now = cur.fetchone()["now"]
            link = FrameworkMessageRecoveryLink(task_id=new_id, predecessor_task_id=task_id,
                predecessor_attempt_id=predecessor["attempt_id"], predecessor_owner_epoch=owner["owner_epoch"],
                budget_sha256=approval_value_hash(budget.model_dump(mode="json")), admitted_at=now, **proof)
            ordinary_pending = pending_read is not None and proof.get("pending_sha256_version") != 8
            advanced_unreserved = (ordinary_pending
                and (pending_read.ready_model_call is not None or pending_read.completed_model_call is not None)
                and stage.recoveries and stage.recoveries[-1].pending_sha256_version == 7
                and pending_read.source.task_id != task_id)
            transferred_settlement = (ordinary_pending and pending_read.completed_model_call is not None
                and bool(pending_read.completed_model_call.reservation_transfers))
            summary_settlement = (ordinary_pending and pending_read.completed_model_call is not None
                and pending_read.completed_model_call.intent.purpose == "summary")
            child_pause = proof.get("pending_sha256_version") == 8
            extended_pause = (child_pause and stage.recoveries and stage.recoveries[-1].pending_sha256_version == 8
                and len(pending_read.event_references) > len(stage.recoveries[-1].native_event_references))
            required_version = (66 if extended_pause else
                64 if child_pause and pending_read.has_pause_projection else
                63 if child_pause else
                62 if inherit_pause else 60 if summary_settlement else 59 if transferred_settlement else
                58 if advanced_unreserved and pending_read.completed_model_call is not None else
                57 if advanced_unreserved else
                56 if proof.get("pending_sha256_version") == 7 else
                55 if proof.get("pending_sha256_version") == 6 else
                54 if proof.get("pending_sha256_version") == 5 else
                53 if proof.get("pending_source") is not None
                and proof.get("pending_sha256_version") == 3 else
                52 if proof.get("pending_sha256_version") == 4 else
                51 if proof["resume_phase"] == "native_continuing" else
                34 if proof["resume_phase"] == "settlement_only" else
                22 if proof["resume_phase"] == "settling" else
                11 if proof["resume_phase"] == "finalizing" else
                5 if stage.phase == "runtime_submitted" else
                4 if stage.phase == "orchestrating" else 3)
            updated = validate_message_stage(stage.model_copy(update={"schema_version": max(stage.schema_version,
                required_version),
                "recoveries": [*stage.recoveries, link],
                "updated_at": now}).model_dump())
            cur.execute(f"UPDATE {message_stage_table(self._settings)} SET record=%s::jsonb WHERE task_id=%s",
                (updated.model_dump_json(), origin["id"]))
            cur.execute(f"INSERT INTO {self._settings.database.postgres_task_outbox_table}(event_key,stream,payload) "
                "VALUES (%s,%s,%s::jsonb)", (f"agent_turn:{new_id}", self._settings.orchestration.agent_task_v2_stream,
                    command.model_dump_json()))
            tasks._event(cur, created, "framework.message_recover_queued", {"origin_task_id": origin["id"],
                "predecessor_task_id": task_id, "predecessor_attempt_id": predecessor["attempt_id"],
                "binding_id": binding.binding_id, "resume_phase": proof["resume_phase"],
                "pause_request_inherited": created["pause_requested"],
                **({"native_event_references_sha256": approval_value_hash(proof["native_event_references"])}
                    if "native_event_references" in proof else {}),
                "result_reference": proof.get("result_reference")})
            return tasks._record(created)
