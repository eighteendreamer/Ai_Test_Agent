"""Durable reconciliation and safe successors for failed native approval tasks.

No upstream counterpart (checked: inbox/outbox, runtime owner, native decision
journal, integration plan §5.2/5.3): framework persistence cannot decide whether
an application tool's external effect is known. Never reset a terminal task.
"""
from __future__ import annotations

import asyncio
import json
import logging
from uuid import NAMESPACE_URL, uuid5

from pydantic import ValidationError

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
from src.runtime.postgres_runtime_owner import (
    assert_runtime_owner, configure_runtime_owner_transaction, lock_owner_row,
)
from src.schemas.agent_task import AgentTaskCommandV2
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.framework_approval import approval_value_hash


logger = logging.getLogger(__name__)
APPROVAL_EXECUTIONS = frozenset({"approval_resume", "approval_recover"})
RECOVERY_TASKS = APPROVAL_EXECUTIONS | {"framework_reconcile"}


def _successor_task_id(operation, parent_id, attempt_id):
    return str(uuid5(NAMESPACE_URL, f"framework:{operation}:{parent_id}:{attempt_id}"))


def require_recovery_origin(cur, tasks, session, binding, origin):
    prepared = prepare_application_recovery(cur, tasks._settings, session, binding, origin)
    if prepared is not None:
        return prepared
    pending = (session["metadata"] or {}).get("pending_turn") or {}
    control = (session["metadata"] or {}).get("control") or {}
    if (origin["operation"] not in APPROVAL_EXECUTIONS or origin["status"] not in {"failed", "recovery_required"}
        or not origin["attempt_id"] or origin["interrupt_requested"]
        or origin["runtime_binding"] != binding.model_dump(mode="json")
        or origin["session_id"] != session["id"] or origin["project_id"] != session["project_id"]
        or origin["turn_id"] != binding.turn_id
        or pending.get("turn_id") != binding.turn_id
        or (pending.get("context_bundle") or {}).get("runtime_binding") != binding.model_dump(mode="json")
        or control.get("last_interrupt_binding_id") == binding.binding_id):
        raise FrameworkApprovalRecoveryRequired("Origin no longer belongs to a recoverable framework Turn")
    cur.execute(f"SELECT id FROM {tasks._tasks} WHERE session_id=%s AND turn_id=%s AND interrupt_requested LIMIT 1",
        (binding.session_id, binding.turn_id))
    if cur.fetchone() is not None:
        raise FrameworkApprovalRecoveryRequired("Explicitly interrupted Turn cannot resume automatically")


def is_expired_reconciliation(row):
    """Only a lost running attempt permits another deterministic reconciliation.

    A safety rejection or a returned database error is not a retry instruction.
    The original task and attempt stay terminal even when this returns True.
    """
    return (row["operation"] == "framework_reconcile" and row["status"] == "recovery_required"
        and row["error_code"] == "execution_owner_expired" and bool(row["attempt_id"])
        and not row["interrupt_requested"])


def prepare_application_recovery(cur, settings, session, binding, origin):
    from src.runtime.framework_approval_finalization import prepare_approval_finalization
    from src.runtime.framework_approval_settlement import prepare_approval_settlement
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    try:
        settled = prepare_approval_settlement(cur, settings, session, binding, origin)
        return settled if settled is not None else prepare_approval_finalization(cur, settings, session, binding, origin)
    except (FrameworkMessageStageRecoveryRequired, ValidationError) as exc:
        raise FrameworkApprovalRecoveryRequired("Approval application recovery facts require reconciliation") from exc


def reconciliation_origin(cur, tasks, session, binding, row):
    cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (row["reference_id"],))
    origin = cur.fetchone()
    if origin is None:
        raise FrameworkApprovalRecoveryRequired("Reconciliation origin is missing")
    require_recovery_origin(cur, tasks, session, binding, origin)
    if (row["input_payload"].get("origin_task_id") != origin["id"]
        or row["input_payload"].get("origin_attempt_id") != origin["attempt_id"]
        or row["session_id"] != origin["session_id"] or row["turn_id"] != origin["turn_id"]
        or row["project_id"] != origin["project_id"] or row["runtime_binding"] != origin["runtime_binding"]):
        raise FrameworkApprovalRecoveryRequired("Reconciliation origin attempt or binding changed")
    predecessor = origin
    if row["parent_task_id"] != origin["id"]:
        cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (row["parent_task_id"],))
        predecessor = cur.fetchone()
        payload = row["input_payload"]
        if predecessor is not None and ("adjudication_id" in payload or not is_expired_reconciliation(predecessor)):
            from src.runtime.framework_approval_adjudication import require_adjudicated_reconciliation

            require_adjudicated_reconciliation(cur, tasks._settings, row, predecessor)
        if (predecessor is None
            or predecessor["reference_id"] != origin["id"]
            or predecessor["input_payload"].get("origin_task_id") != origin["id"]
            or predecessor["input_payload"].get("origin_attempt_id") != origin["attempt_id"]
            or predecessor["session_id"] != row["session_id"] or predecessor["turn_id"] != row["turn_id"]
            or predecessor["project_id"] != row["project_id"] or predecessor["runtime_binding"] != row["runtime_binding"]
            or payload.get("predecessor_task_id") != predecessor["id"]
            or payload.get("predecessor_attempt_id") != predecessor["attempt_id"]):
            raise FrameworkApprovalRecoveryRequired("Reconciliation predecessor has no matching expired attempt")
    return origin, predecessor


def require_reconciliation_claim(cur, tasks, session, binding, row, owner):
    origin, predecessor = reconciliation_origin(cur, tasks, session, binding, row)
    if (owner["task_id"] not in {predecessor["id"], row["id"]}
        or (owner["task_id"] == predecessor["id"] and owner["attempt_id"] != predecessor["attempt_id"])):
        raise FrameworkApprovalRecoveryRequired("Reconciliation coordinator attempt changed")
    if (row["input_payload"] or {}).get("application_scope") == "paused_application_settlement":
        from src.runtime.framework_approval_settlement import ApprovalSettlementPreparation

        prepared = prepare_application_recovery(cur, tasks._settings, session, binding, origin)
        if (not isinstance(prepared, ApprovalSettlementPreparation) or not prepared.source.paused
            or row["input_hash"] != approval_value_hash(row["input_payload"])):
            raise FrameworkApprovalRecoveryRequired("Paused reconciliation differs from its issued application scope")
    return origin


def require_successor_lineage(cur, settings, row):
    """Verify durable issuance without granting permission to re-enter a port."""
    cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s FOR UPDATE",
        (row["parent_task_id"],))
    parent = cur.fetchone()
    payload = row["input_payload"]
    result = (parent or {}).get("result_payload") or {}
    proof = payload.get("recovery_proof")
    if (parent is None or parent["operation"] != "framework_reconcile" or parent["status"] != "completed"
        or parent["result_status"] != "reconciled" or parent["runtime_binding"] != row["runtime_binding"]
        or parent["session_id"] != row["session_id"] or parent["turn_id"] != row["turn_id"]
        or payload.get("reconciliation_task_id") != parent["id"] or result.get("successor_task_id") != row["id"]
        or not isinstance(proof, dict) or result.get("proof") != proof
        or proof.get("origin_task_id") != parent["reference_id"]
        or proof.get("origin_task_id") != payload.get("origin_task_id")
        or proof.get("origin_attempt_id") != payload.get("origin_attempt_id")
        or proof.get("decision_id") != payload.get("decision_id")):
        raise FrameworkApprovalRecoveryRequired("Recovery successor has no matching durable reconciliation proof")
    return proof


def require_successor_proof(cur, settings, row):
    """Validate issuance and the scope of the requested recovery operation."""
    proof = require_successor_lineage(cur, settings, row)
    if proof.get("scope") == "application_finalization":
        from src.runtime.framework_approval_finalization import validate_finalization_link

        validate_finalization_link(cur, settings, row)
    elif proof.get("scope") in ("application_settlement", "paused_application_settlement"):
        from src.runtime.framework_approval_settlement import validate_settlement_link

        validate_settlement_link(cur, settings, row)
    else:
        if proof.get("schema_version") != 1 or proof.get("scope") is not None:
            raise FrameworkApprovalRecoveryRequired("Native recovery proof has an unsupported scope or format")
        require_native_recovery_scope(cur, settings, RuntimeBinding.model_validate(row["runtime_binding"]))
    return proof


def require_native_recovery_scope(cur, settings, binding):
    """A native-decision proof cannot authorize application-result recovery.

    No upstream counterpart (checked: message recovery finalizing proof,
    approval reconciliation, v4 §9.4/§10.2): after the result boundary, only
    a separately admitted finalizer-only continuation may consume the asset.
    Recheck both before publication and before claiming an older queued proof.
    """
    from src.runtime.framework_message_stages import message_stage_table

    cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE binding_id=%s FOR UPDATE",
        (binding.binding_id,))
    row = cur.fetchone()
    manifest = ((row["record"] if row is not None else {}).get("source_manifest") or {})
    if ("runtime_result_asset" in manifest or "paused_runtime_result_asset" in manifest or "application_projection_commit" in manifest
        or _has_completed_boundary(cur, settings, binding)):
        raise FrameworkApprovalRecoveryRequired(
            "Original application result requires finalization-only proof, not native continuation")


def _has_completed_boundary(cur, settings, binding):
    from src.runtime.framework_event_completion import completion_event_id

    # A durable typed completion event is enough to forbid native replay, not
    # enough to seal a result. A missing declaration still requires the shared
    # exact-original reader; invalid/missing materials never allow graph replay.
    cur.execute(f"SELECT id FROM {settings.database.postgres_event_table} WHERE session_id=%s AND "
        "(id=%s OR (type='runtime.turn_completed' AND payload->>'turn_id'=%s)) LIMIT 1",
        (binding.session_id, completion_event_id(binding), binding.turn_id))
    return cur.fetchone() is not None


class FrameworkApprovalRecovery:
    def __init__(self, tasks, continuation=None, *, native_reader=None):
        self._tasks, self._settings, self._continuation = tasks, tasks._settings, continuation
        self._native_reader = native_reader

    def _publish(self, cur, origin, *, operation, reference_id, parent_id, input_payload):
        tasks = self._tasks
        task_id = _successor_task_id(operation, parent_id, origin["attempt_id"])
        command = AgentTaskCommandV2(task_id=task_id, operation=operation, session_id=origin["session_id"],
            turn_id=origin["turn_id"], project_id=origin["project_id"], request_id=origin["request_id"],
            trace_id=origin["trace_id"], run_id=origin["run_id"], run_item_id=origin["run_item_id"],
            reference_id=reference_id, parent_task_id=parent_id, root_trace_id=origin["root_trace_id"],
            runtime_binding=RuntimeBinding.model_validate(origin["runtime_binding"]))
        # Pause is execution intent. Carry it with the same work, never with
        # the reconciliation task that only publishes its continuation.
        cur.execute(f"""INSERT INTO {tasks._tasks}
            (id,session_id,operation,turn_id,project_id,request_id,trace_id,run_id,run_item_id,
             idempotency_key,input_hash,input_payload,reference_id,parent_task_id,root_trace_id,runtime_binding,
             pause_requested,pause_reason)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s::jsonb,%s,%s) RETURNING *""",
            (task_id, command.session_id, operation, command.turn_id, command.project_id, command.request_id,
                command.trace_id, command.run_id, command.run_item_id, tasks._idempotency_key(operation, task_id),
                approval_value_hash(input_payload), json.dumps(input_payload, ensure_ascii=False), reference_id,
                parent_id, command.root_trace_id, command.runtime_binding.model_dump_json(),
                operation == "approval_recover" and origin["pause_requested"],
                origin["pause_reason"] if operation == "approval_recover" else ""))
        row = cur.fetchone()
        cur.execute(f"INSERT INTO {self._settings.database.postgres_task_outbox_table} (event_key,stream,payload) "
            "VALUES (%s,%s,%s::jsonb)", (f"agent_turn:{task_id}", self._settings.orchestration.agent_task_v2_stream,
                command.model_dump_json()))
        tasks._event(cur, row, f"framework.{operation}_queued", {"origin_task_id": origin["id"],
            "origin_attempt_id": origin["attempt_id"], "binding_id": command.runtime_binding.binding_id,
            "pause_request_inherited": row["pause_requested"]})
        return tasks._record(row)

    def ensure(self, task_id):
        tasks = self._tasks
        with postgres_connect(self._settings) as connection, connection.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            cur.execute(f"SELECT session_id FROM {tasks._tasks} WHERE id=%s", (task_id,))
            identity = cur.fetchone()
            if identity is None:
                raise KeyError(task_id)
            session = tasks._lock_session(cur, identity["session_id"])
            cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s", (task_id,))
            predecessor = cur.fetchone()
            if (predecessor["runtime_binding"] is None or predecessor["operation"] not in RECOVERY_TASKS
                or predecessor["status"] not in {"failed", "recovery_required"}
                or (predecessor["operation"] == "framework_reconcile" and not is_expired_reconciliation(predecessor))):
                return None
            binding = RuntimeBinding.model_validate(predecessor["runtime_binding"])
            owner = lock_owner_row(cur, self._settings, binding)
            cur.execute(f"SELECT * FROM {tasks._tasks} WHERE operation='framework_reconcile' AND parent_task_id=%s",
                (task_id,))
            existing = cur.fetchone()
            if existing is not None:
                return tasks._record(existing)
            try:
                if predecessor["operation"] == "framework_reconcile":
                    origin, _ = reconciliation_origin(cur, tasks, session, binding, predecessor)
                    prepared = prepare_application_recovery(cur, self._settings, session, binding, origin)
                else:
                    origin = predecessor
                    prepared = require_recovery_origin(cur, tasks, session, binding, origin)
            except FrameworkApprovalRecoveryRequired as exc:
                logger.info("framework_recovery_not_admitted", extra={"origin_task_id": task_id,
                    "binding_id": binding.binding_id, "reason": str(exc)})
                return None
            if (session["lease_active"] or owner["task_id"] != task_id
                or owner["attempt_id"] != predecessor["attempt_id"]):
                logger.info("framework_recovery_owner_unavailable", extra={"task_id": task_id,
                    "binding_id": binding.binding_id, "lease_active": session["lease_active"]})
                return None
            payload = {"origin_task_id": origin["id"], "origin_attempt_id": origin["attempt_id"]}
            from src.runtime.framework_approval_settlement import ApprovalSettlementPreparation, PAUSED_SCOPE

            if isinstance(prepared, ApprovalSettlementPreparation) and prepared.source.paused:
                from src.runtime.framework_approval_finalization import _save

                payload["application_scope"] = PAUSED_SCOPE
                cur.execute("SELECT clock_timestamp() AS now")
                _save(cur, self._settings, prepared.source.stage.model_copy(update={
                    "schema_version": max(43, prepared.source.stage.schema_version), "updated_at": cur.fetchone()["now"]}))
            if predecessor["operation"] == "framework_reconcile":
                payload.update(predecessor_task_id=task_id, predecessor_attempt_id=predecessor["attempt_id"])
            created = self._publish(cur, origin, operation="framework_reconcile", reference_id=origin["id"],
                parent_id=task_id, input_payload=payload)
        logger.info("framework_reconciliation_admitted", extra={"origin_task_id": origin["id"], "task_id": created.id,
            "predecessor_task_id": task_id, "binding_id": binding.binding_id})
        return created

    async def apply(self, task):
        try:
            inspection = await asyncio.to_thread(self._completed_origin, task)
            original = None
            if inspection is not None:
                from src.runtime.framework_runtime_results import FrameworkRuntimeResults

                if self._native_reader is None:
                    raise FrameworkApprovalRecoveryRequired("Completed approval requires its source-only native reader")
                origin_id, candidate = inspection
                results = FrameworkRuntimeResults(self._tasks)
                if candidate is None:
                    original = await results.read_completed_approval(task.runtime_binding, origin_id,
                        continuation=self._continuation, native_reader=self._native_reader)
                else:
                    from langgraph._internal._constants import CONFIG_KEY_CHECKPOINTER

                    graph_input, source = candidate
                    async with self._native_reader(graph_input, source=source) as (agent, saver):
                        snapshot = await agent.aget_state({"configurable": {
                            "thread_id": source.binding.thread_id, CONFIG_KEY_CHECKPOINTER: saver}}, subgraphs=True)
                        if snapshot.next or snapshot.tasks or snapshot.interrupts:
                            # This is only a position inspection, not a proof or
                            # fallback after a failed terminal-original read.
                            logger.info("framework_reconciliation_native_pending", extra={
                                "task_id": task.id, "origin_task_id": origin_id,
                                "binding_id": task.runtime_binding.binding_id})
                        else:
                            original = await results.read_completed_approval(task.runtime_binding, origin_id,
                                continuation=self._continuation, agent=agent, saver=saver)
            result = await asyncio.to_thread(self._apply, task, original)
        except Exception as exc:
            logger.warning("framework_reconciliation_rejected", extra={"task_id": task.id,
                "origin_task_id": task.reference_id, "error_type": type(exc).__name__})
            raise
        logger.info("framework_reconciliation_succeeded", extra={"task_id": task.id, "successor_task_id": result.id,
            "binding_id": task.runtime_binding.binding_id, "origin_task_id": task.reference_id,
            "result_asset_sealed": original is not None, "scope": result.input["recovery_proof"].get("scope", "native_decision")})
        return result

    def _owned_origin(self, cur, task):
        if self._continuation is None or task.runtime_owner is None:
            raise FrameworkApprovalRecoveryRequired("Reconciliation requires its owned native continuation service")
        tasks, owner = self._tasks, task.runtime_owner
        configure_runtime_owner_transaction(cur, self._settings)
        assert_runtime_owner(cur, self._settings, owner)
        session = tasks._lock_session(cur, task.session_id)
        cur.execute(f"SELECT * FROM {tasks._tasks} WHERE id=%s FOR UPDATE", (task.id,))
        row = cur.fetchone()
        if (row is None or row["operation"] != "framework_reconcile" or row["status"] != "running"
            or row["attempt_id"] != owner.attempt_id or row["lease_token"] != owner.owner_token
            or row["runtime_binding"] != owner.binding.model_dump(mode="json")):
            raise FrameworkApprovalRecoveryRequired("Reconciliation differs from its owned task")
        origin = require_reconciliation_claim(cur, tasks, session, owner.binding, row,
            {"task_id": task.id, "attempt_id": owner.attempt_id})
        return session, row, origin

    def _completed_origin(self, task):
        from src.runtime.framework_approval_finalization import _stage
        from src.runtime.framework_runtime_results import _approval_preparation
        from src.runtime.framework_event_completion import original_checkpoint_source

        with postgres_connect(self._settings) as connection, connection.cursor() as cur:
            session, _, origin = self._owned_origin(cur, task)
            if prepare_application_recovery(cur, self._settings, session, task.runtime_binding, origin) is not None:
                return None
            if _has_completed_boundary(cur, self._settings, task.runtime_binding):
                return origin["id"], None
            # No application tail is NOT proof that the graph is unfinished.
            # Inspect only the original prepared schema/source, outside locks.
            stage = _stage(cur, self._settings, task.runtime_binding)
            preparation = _approval_preparation(stage, origin) if stage is not None else None
            if preparation is not None:
                source = original_checkpoint_source(cur, self._settings, task.runtime_binding, origin, preparation.owner_epoch)
                return origin["id"], (preparation.graph_input_asset, source)
            return None

    def _seal_original(self, cur, binding, origin, original):
        from src.runtime.framework_approval_result_reader import read_approval_originals
        from src.runtime.framework_approval_finalization import _stage
        from src.runtime.framework_runtime_results import _freeze_runtime_result

        current = read_approval_originals(cur, self._tasks, binding, origin["id"], self._continuation, allow_unsealed=True)
        if current != original.originals:
            raise FrameworkApprovalRecoveryRequired("Original approval materials changed before owned sealing")
        preparation = current[0]
        if (preparation.task_id != origin["id"] or preparation.attempt_id != origin["attempt_id"]
            or preparation.graph_input_asset.feature_flags.get("result_projection_version") != 1
            or original.verification_results is None):
            raise FrameworkApprovalRecoveryRequired("Original approval lacks its deterministic result preparation")
        if original.completion is None:
            from src.runtime.framework_event_completion import seal_reconstructed_event_log
            from src.runtime.framework_approval_result_reader import project_original_approval_result

            if original.native_read is None or original.native_read.checkpoint_event_prefix is None:
                raise FrameworkApprovalRecoveryRequired("Original approval lacks its exact native read material")
            read = seal_reconstructed_event_log(cur, self._tasks, current[-1], preparation.graph_input_asset,
                original.native_read, current[3], original.runtime_result.state["event_log"])
            projected, verifications = project_original_approval_result(preparation, current[-1], read,
                original.native_read, current[2])
            if projected != original.runtime_result or verifications != original.verification_results:
                raise FrameworkApprovalRecoveryRequired("Original approval projection changed before owned sealing")
        initial = preparation.graph_input_asset.runtime_preparation
        _freeze_runtime_result(cur, self._settings, binding, _stage(cur, self._settings, binding), origin,
            owner_epoch=preparation.owner_epoch, result=original.runtime_result.model_dump(mode="json"),
            assistant_message_id=initial.identity.assistant_message_id,
            user_message=initial.initial_state["user_message"],
            verifications=[item.model_dump(mode="json") for item in original.verification_results])

    def _apply(self, task, original=None):
        tasks, owner = self._tasks, task.runtime_owner
        with postgres_connect(self._settings) as connection, connection.cursor() as cur:
            session, row, origin = self._owned_origin(cur, task)
            from src.runtime.framework_approval_finalization import _save
            from src.schemas.framework_message_stage import (
                FrameworkApprovalFinalizationLink, FrameworkApprovalFinalizationProof,
            )
            from src.runtime.framework_approval_settlement import ApprovalSettlementPreparation

            if original is not None:
                self._seal_original(cur, owner.binding, origin, original)
            prepared = prepare_application_recovery(cur, self._settings, session, owner.binding, origin)
            settling = isinstance(prepared, ApprovalSettlementPreparation)
            if prepared is None:
                require_native_recovery_scope(cur, self._settings, owner.binding)
                plan, consumed = self._continuation.inspect_decision_in_transaction(cur, owner.binding, origin)
                cur.execute(f"SELECT * FROM {self._settings.database.postgres_tool_job_table} "
                    "WHERE session_id=%s AND turn_id=%s ORDER BY id FOR UPDATE", (task.session_id, task.turn_id))
                jobs = cur.fetchall()
                from src.runtime.framework_approval_continuation import TERMINAL_JOBS

                for job in jobs:
                    if (job["metadata"].get("framework_binding_id") != owner.binding.binding_id
                        or (job["status"] not in TERMINAL_JOBS
                            and not (job["status"] == "waiting_approval" and job["started_at"] is None))):
                        raise FrameworkApprovalRecoveryRequired("Turn has unknown tool effects; reconciliation cannot dispatch")
                proof = {"schema_version": 1, "origin_task_id": origin["id"], "origin_attempt_id": origin["attempt_id"],
                    "decision_id": plan.receipt.decision_id, "decision_hash": plan.receipt.decision_hash,
                    "native_consumed": consumed, "tool_job_id": plan.job.id, "tool_job_status": plan.job.status.value,
                    "tool_output_hash": approval_value_hash(plan.job.output_payload)}
            else:
                if settling:
                    source = prepared.source
                    stage, asset, budget, predecessor_epoch = (source.stage, source.asset,
                        prepared.budget, prepared.predecessor_epoch)
                else:
                    stage, asset, budget, predecessor_epoch = prepared
                cur.execute("SELECT clock_timestamp() AS now")
                now = cur.fetchone()["now"]
                successor_id = _successor_task_id("approval_recover", task.id, origin["attempt_id"])
                commit = source.commit if settling else None
                link_type = source.link_type if settling else FrameworkApprovalFinalizationLink
                link = link_type(task_id=successor_id, predecessor_task_id=origin["id"],
                    predecessor_attempt_id=origin["attempt_id"], predecessor_owner_epoch=predecessor_epoch,
                    budget_sha256=approval_value_hash(budget.model_dump(mode="json")), admitted_at=now,
                    source_sha256=stage.source_sha256 if settling else asset.source_sha256, execution_sha256=asset.execution_sha256,
                    model_calls_sha256=commit.model_calls_sha256 if settling else asset.model_calls_sha256,
                    result_reference=source.result_reference if settling else asset.runtime_result.snapshot.id,
                    result_sha256=approval_value_hash(commit.model_dump(mode="json")) if settling else asset.asset_sha256)
                proof_type = source.proof_type if settling else FrameworkApprovalFinalizationProof
                field = "settlement" if settling else "finalization"
                proof = proof_type(origin_task_id=origin["id"], origin_attempt_id=origin["attempt_id"],
                    decision_id=origin["input_payload"]["decision_id"],
                    **{field: link.model_dump(mode="json", exclude={"owner_attempt_id", "owner_epoch"})}).model_dump(mode="json")
                links_field = source.links_field if settling else "approval_finalizations"
                _save(cur, self._settings, stage.model_copy(update={"schema_version": max(source.minimum_version if settling else 18, stage.schema_version),
                    links_field: [*getattr(stage, links_field), link], "updated_at": now}))
            successor = self._publish(cur, origin, operation="approval_recover", reference_id=origin["reference_id"],
                parent_id=task.id, input_payload={**origin["input_payload"], "origin_task_id": origin["id"],
                    "origin_attempt_id": origin["attempt_id"], "reconciliation_task_id": task.id, "recovery_proof": proof})
            cur.execute(f"UPDATE {tasks._tasks} SET result_payload=%s::jsonb WHERE id=%s",
                (json.dumps({"successor_task_id": successor.id, "proof": proof}), task.id))
            if settling and source.paused:
                # Publication and all original reads can block. An admission
                # check before those writes cannot authorize their commit.
                assert_runtime_owner(cur, self._settings, owner)
            tasks._update_status(cur, row, "completed", "reconciled", None)
            tasks._clear_lease(cur, row)
            metadata = dict(session["metadata"])
            for key in ("turn_lease_turn_id", "turn_lease_owner", "turn_lease_token", "turn_lease_expires_at"):
                metadata.pop(key, None)
            next_state = ("paused" if source.paused else "completed") if settling else "waiting_approval"
            metadata["control"] = ({**(metadata.get("control") or {}), **source.commit.control} if settling and source.paused else
                {**(metadata.get("control") or {}),
                    "control_state": "pause_requested" if origin["pause_requested"] and not settling else next_state,
                    "is_interrupted": False, "is_resumable": False})
            cur.execute(f"UPDATE {tasks._session_table} SET status=%s,metadata=%s::jsonb, "
                "state_revision=state_revision+1,updated_at=clock_timestamp() WHERE id=%s",
                (next_state, json.dumps(metadata, ensure_ascii=False), task.session_id))
            tasks._event(cur, row, "framework.recovery_succeeded", {"successor_task_id": successor.id,
                "origin_task_id": origin["id"], "binding_id": owner.binding.binding_id})
            return successor
