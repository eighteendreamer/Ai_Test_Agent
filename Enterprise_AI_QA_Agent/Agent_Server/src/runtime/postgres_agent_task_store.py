"""Agent input inbox, execution attempts and Outbox in PostgreSQL transactions.

Uses the same session row lock and lease as PostgresSessionStore. Redis carries
only command identity; the input and execution outcome remain database facts.
"""
from __future__ import annotations

import asyncio
from collections.abc import Callable
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_schema_lifecycle import (
    PostgresConflictTarget,
    PostgresSchemaRelation,
    initialize_postgres_component,
)
from src.runtime.store import ContinuationLeaseLostError
from src.runtime.task_deferred import TaskDeferred
from src.runtime.framework_submission_preparation import PreparedFrameworkSubmission
from src.schemas.agent_task import (
    AgentTaskCommand,
    AgentTaskCommandV2,
    AgentTaskExecution,
    AgentTaskRecord,
    FrameworkManualResumeTaskInput,
    TERMINAL_AGENT_TASK_STATUSES,
)
from src.schemas.runtime_binding import RuntimeBinding, RuntimeExecutionOwner
from src.runtime.postgres_runtime_owner import (
    assert_runtime_owner, initialize_runtime_owners, lock_owner_row,
    register_runtime_binding, runtime_owner_table, configure_runtime_owner_transaction,
    verify_runtime_bindings,
)
from src.runtime.framework_approval_journal import initialize_framework_approvals
from src.runtime.framework_approval_recovery import APPROVAL_EXECUTIONS, require_successor_lineage
from src.schemas.framework_model_call import FrameworkModelBudget
from src.schemas.session import (
    ApprovalDecisionRequest,
    ChatMessage,
    ExecutionEvent,
    ResumeSessionRequest,
    SendMessageRequest,
    ToolApprovalRequest,
    ToolApprovalStatus,
)

logger = logging.getLogger(__name__)
PAUSE_PREDECESSORS = {"message", "message_recover", "manual_resume"} | APPROVAL_EXECUTIONS


class AgentSubmissionConflict(ValueError):
    pass


class PostgresAgentTaskStore:
    MAX_COORDINATOR_DEPTH = 5

    def __init__(self, settings, session_store) -> None:
        self._settings = settings
        self._sessions = session_store
        self._tasks = settings.database.postgres_agent_task_table
        self._attempts = settings.database.postgres_agent_attempt_table
        self._session_table = settings.database.postgres_session_table

    async def initialize(self):
        from src.runtime.framework_approval_journal import framework_approval_tables
        from src.runtime.framework_message_stages import message_stage_table

        links, receipts = framework_approval_tables(self._settings)
        await asyncio.to_thread(
            initialize_postgres_component, self._settings, "agent_tasks",
            (
                PostgresSchemaRelation(self._tasks,
                    ("id", "sequence", "session_id", "operation", "turn_id", "project_id",
                        "request_id", "trace_id", "run_id", "run_item_id", "priority",
                        "idempotency_key", "input_hash", "input_payload", "user_message_id",
                        "reference_id", "status", "attempt_id", "attempt_no", "worker_id",
                        "lease_token", "resource_id", "fencing_token", "waiting_reason",
                        "result_status", "error_code", "runtime_binding", "interrupt_requested",
                        "pause_requested", "pause_reason",
                        "created_at", "updated_at", "parent_task_id", "root_trace_id", "result_payload"),
                    unique_keys=(("id",), ("session_id", "idempotency_key")), serial_columns=("sequence",),
                    conflict_targets=(
                        PostgresConflictTarget(("session_id", "turn_id"),
                            "runtime_binding IS NOT NULL AND operation='message'"),
                        PostgresConflictTarget(("session_id", "reference_id"),
                            "runtime_binding IS NOT NULL AND operation='approval_resume'"),
                    )),
                PostgresSchemaRelation(self._attempts,
                    ("id", "task_id", "attempt_no", "worker_id", "lease_token", "status",
                        "error_code", "started_at", "finished_at"),
                    unique_keys=(("id",), ("task_id", "attempt_no"))),
                PostgresSchemaRelation(runtime_owner_table(self._settings),
                    ("binding_id", "session_id", "turn_id", "thread_id", "runtime_binding", "owner_epoch",
                        "owner_token", "task_id", "attempt_id", "worker_id", "expires_at", "execution_state"),
                    conflict_keys=(("binding_id",), ("thread_id",), ("session_id", "turn_id"))),
                PostgresSchemaRelation(f"public.{links}",
                    ("approval_id", "binding_id", "checkpoint_ns", "checkpoint_id", "graph_task_id",
                        "resume_index", "source_message_id", "tool_call_id", "link"),
                    conflict_keys=(("approval_id",), ("binding_id", "checkpoint_ns", "source_message_id", "tool_call_id"),
                        ("binding_id", "checkpoint_ns", "checkpoint_id", "graph_task_id", "resume_index"))),
                PostgresSchemaRelation(f"public.{receipts}",
                    ("decision_id", "approval_id", "decision", "decision_hash", "state", "created_at",
                        "delivered_at", "applied_at", "proof", "last_error"),
                    unique_keys=(("decision_id",), ("approval_id",))),
                PostgresSchemaRelation(message_stage_table(self._settings), ("task_id", "binding_id", "record"),
                    unique_keys=(("task_id",), ("binding_id",))),
            ),
            self._initialize_sync,
            verify=lambda cur: verify_runtime_bindings(cur, self._settings),
        )

    async def submit(self, command: AgentTaskCommand, payload: SendMessageRequest,
                     message: ChatMessage, *, idempotency_key: str) -> AgentTaskRecord:
        return await asyncio.to_thread(
            self._submit_sync,
            command,
            payload,
            message,
            idempotency_key,
        )

    async def submit_v2(
        self,
        command: AgentTaskCommandV2,
        payload: SendMessageRequest,
        message: ChatMessage,
        *,
        idempotency_key: str,
        model_budget: FrameworkModelBudget | None = None,
    ) -> AgentTaskRecord:
        """Persist task, binding and an explicitly supplied budget atomically.

        Budgetless historical callers retain their existing storage contract;
        the production Worker defers graph execution until a budget exists.
        """
        return await asyncio.to_thread(
            self._submit_v2_sync,
            command,
            payload,
            message,
            idempotency_key,
            model_budget,
        )

    async def submit_prepared_message(
        self,
        command: AgentTaskCommand,
        payload: SendMessageRequest,
        message: ChatMessage,
        *,
        idempotency_key: str,
        prepare_framework_submission: Callable[[], PreparedFrameworkSubmission | None],
    ) -> AgentTaskRecord:
        """Admit one API intent using its original message idempotency identity.

        A synchronous, side-effect-free preparer runs only after the existing
        Session lock and duplicate check. Retries reuse the first committed
        route/binding/budget, even if admission configuration has since changed.
        None selects legacy; direct submit_v2 retains its stricter wire identity.
        """
        return await asyncio.to_thread(self._submit_prepared_message_sync, command, payload, message,
            idempotency_key, prepare_framework_submission)

    async def find_message_submission(self, session_id: str, payload: SendMessageRequest, *,
                                      idempotency_key: str) -> AgentTaskRecord | None:
        """Read an API receipt before external preparation, without holding locks.

        A miss is advisory, not an admission right: submit_prepared_message must
        recheck under its original Session lock before any write. Direct v2 and
        other operation identities remain outside this API message lookup.
        """
        def read():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                row = self._find_idempotent(cur, session_id, self._idempotency_key("message", idempotency_key),
                    self._input_hash("message", payload.model_dump(mode="json")), message_intent=True)
                return AgentTaskRecord.model_validate(row) if row is not None else None
        return await asyncio.to_thread(read)

    async def find_resume_submission(self, session_id: str, payload: ResumeSessionRequest, *,
                                     idempotency_key: str) -> AgentTaskRecord | None:
        """Return the original receipt independently of the current checkpoint.

        Like message receipt reads, a miss grants no admission rights. New
        submissions still recheck their exact v1/v2 digest under Session locks.
        """
        def read():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY")
                cur.execute(f"SELECT * FROM {self._tasks} WHERE session_id=%s AND idempotency_key=%s",
                    (session_id, self._idempotency_key("manual_resume", idempotency_key)))
                row = cur.fetchone()
                if row is None:
                    return None
                try:
                    if row["operation"] != "manual_resume" or not row["reference_id"]:
                        raise ValueError("Resume receipt has a different operation or no reference")
                    binding = RuntimeBinding.model_validate(row["runtime_binding"]) if row["runtime_binding"] else None
                    original = (FrameworkManualResumeTaskInput.model_validate(row["input_payload"]).request
                        if binding else ResumeSessionRequest.model_validate(row["input_payload"]))
                    serialized = payload.model_dump(mode="json")
                    if (original.model_dump(mode="json") != serialized
                        or row["input_hash"] != self._resume_input_hash(serialized, reference_id=row["reference_id"],
                            binding=binding, parent_task_id=row["parent_task_id"])):
                        raise ValueError("Resume receipt differs from its original request identity")
                except (TypeError, ValueError) as exc:
                    logger.warning("agent_resume_receipt_conflict", extra={"session_id": session_id,
                        "task_id": row["id"], "error_type": type(exc).__name__})
                    raise AgentSubmissionConflict("Submission ID already belongs to different resume input") from exc
                return AgentTaskRecord.model_validate(row)
        return await asyncio.to_thread(read)

    async def submit_resume(
        self,
        command: AgentTaskCommand | AgentTaskCommandV2,
        payload: ResumeSessionRequest,
        *,
        idempotency_key: str,
    ) -> AgentTaskRecord:
        if isinstance(command, AgentTaskCommandV2):
            from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
            from src.runtime.framework_tool_materials import with_verified_tool_objects

            try:
                return await asyncio.to_thread(with_verified_tool_objects, self._settings,
                    self._submit_resume_v2_sync, command, payload, idempotency_key)
            except FrameworkMessageStageRecoveryRequired as exc:
                logger.warning("framework_pause_resume_objects_rejected", extra={
                    "binding_id": command.runtime_binding.binding_id, "error_type": type(exc).__name__})
                raise AgentSubmissionConflict("Framework pause tool originals require reconciliation") from exc
        return await asyncio.to_thread(
            self._submit_resume_sync,
            command,
            payload,
            idempotency_key,
        )

    async def submit_approval(
        self,
        command: AgentTaskCommand,
        approval_id: str,
        payload: ApprovalDecisionRequest,
        *,
        idempotency_key: str,
    ) -> AgentTaskRecord:
        return await asyncio.to_thread(
            self._submit_approval_sync,
            command,
            approval_id,
            payload,
            idempotency_key,
        )

    async def submit_new_session(
        self,
        session,
        created_event: ExecutionEvent,
        command: AgentTaskCommand,
        payload: SendMessageRequest,
        message: ChatMessage,
        *,
        idempotency_key: str,
        submission_payload: dict,
    ) -> AgentTaskRecord:
        return await asyncio.to_thread(
            self._submit_new_session_sync,
            session,
            created_event,
            command,
            payload,
            message,
            idempotency_key,
            submission_payload,
        )

    async def get_approval_runtime_binding(self, session_id: str, approval_id: str) -> RuntimeBinding | None:
        from src.runtime.framework_approval_submission import FrameworkApprovalSubmission

        return await asyncio.to_thread(FrameworkApprovalSubmission(self).binding_for, session_id, approval_id)

    async def get_framework_pause_resume_context(self, session_id: str, snapshot_id: str) -> tuple[RuntimeBinding, AgentTaskRecord]:
        """Read server routing identity only; v2 admission rechecks it under locks."""
        def read():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cur.execute(f"SELECT stage,graph_state FROM {self._settings.database.postgres_snapshot_table} "
                    "WHERE id=%s AND session_id=%s", (snapshot_id, session_id))
                snapshot = cur.fetchone()
                if snapshot is None or snapshot["stage"] != "paused":
                    raise AgentSubmissionConflict("Framework resume requires its persisted native pause")
                try:
                    binding = RuntimeBinding.model_validate(
                        ((snapshot["graph_state"] or {}).get("context_bundle") or {}).get("runtime_binding"))
                    if binding.session_id != session_id or binding.runtime_kind != "deepagents":
                        raise ValueError("Pause binding differs from its Session or runtime")
                    cur.execute(f"SELECT task_id,runtime_binding,execution_state FROM {runtime_owner_table(self._settings)} "
                        "WHERE binding_id=%s", (binding.binding_id,))
                    owner = cur.fetchone()
                    if (owner is None or not owner["task_id"] or owner["execution_state"] != "paused"
                        or RuntimeBinding.model_validate(owner["runtime_binding"]) != binding):
                        raise ValueError("Pause has no matching persisted owner")
                    cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s AND session_id=%s",
                        (owner["task_id"], session_id))
                    predecessor = cur.fetchone()
                    if (predecessor is None or predecessor["status"] != "paused"
                        or predecessor["operation"] not in PAUSE_PREDECESSORS
                        or predecessor["runtime_binding"] != binding.model_dump(mode="json")):
                        raise ValueError("Pause has no matching predecessor task")
                except (TypeError, ValueError) as exc:
                    logger.warning("framework_pause_resume_context_rejected", extra={"session_id": session_id,
                        "snapshot_id": snapshot_id, "error_type": type(exc).__name__})
                    raise AgentSubmissionConflict("Framework pause routing requires its original binding and owner") from exc
                return binding, AgentTaskRecord.model_validate(predecessor)
        return await asyncio.to_thread(read)

    async def list_framework_approval_progress(self, session_id: str, turn_id: str):
        from src.runtime.framework_approval_read_model import FrameworkApprovalReadModel

        return await asyncio.to_thread(FrameworkApprovalReadModel(self._settings).list_turn, session_id, turn_id)

    async def submit_approval_v2(self, command: AgentTaskCommandV2, approval_id: str,
                                 payload: ApprovalDecisionRequest) -> AgentTaskRecord:
        """One continuation per approval, independent of the caller's click ID."""
        from src.runtime.framework_approval_submission import FrameworkApprovalSubmission

        return await asyncio.to_thread(FrameworkApprovalSubmission(self).submit, command, approval_id, payload)

    async def get(self, task_id: str, *, framework_capabilities=None) -> AgentTaskExecution:
        return await asyncio.to_thread(self._get_sync, task_id, framework_capabilities)

    async def get_framework_worker_activity(self, task_id: str, *, session_id: str):
        """Read observed attempt boundaries in one snapshot; never grant execution."""
        from src.runtime.framework_worker_activity import (
            ACTIVITY_KEY, WAIT_ACTIVITY_KEY, read_worker_activity,
        )

        def read():
            with postgres_connect(self._settings) as conn, conn.cursor() as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
                cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s AND session_id=%s", (task_id, session_id))
                task = cur.fetchone()
                if task is None:
                    raise KeyError(task_id)
                if task["runtime_binding"] is None:
                    return {}
                cur.execute(f"SELECT id,worker_id,status FROM {self._attempts} WHERE task_id=%s ORDER BY attempt_no",
                    (task_id,))
                attempts = cur.fetchall()
                cur.execute(f"SELECT * FROM {self._settings.database.postgres_event_table} "
                    "WHERE session_id=%s AND payload->>'task_id'=%s "
                    "AND (payload ? %s OR payload ? %s OR type='agent_task.claimed') ORDER BY event_sequence",
                    (session_id, task_id, ACTIVITY_KEY, WAIT_ACTIVITY_KEY))
                return read_worker_activity(task, attempts, cur.fetchall())

        try:
            return await asyncio.to_thread(read)
        except ValueError as exc:
            logger.warning("framework_worker_activity_read_rejected", extra={
                "task_id": task_id, "session_id": session_id, "error_type": type(exc).__name__})
            raise

    async def record_framework_worker_activity_wait(
        self,
        owner: RuntimeExecutionOwner,
        *,
        wait_id: str,
        transition: str,
    ) -> str:
        """Persist a nested Worker wait under the captured owner fence."""
        try:
            event_id = await asyncio.to_thread(
                self._record_framework_worker_activity_wait_sync, owner, wait_id, transition,
            )
        except Exception as exc:
            logger.warning("framework_worker_activity_wait_rejected", extra={
                "binding_id": owner.binding.binding_id, "task_id": owner.task_id,
                "attempt_id": owner.attempt_id, "owner_epoch": owner.owner_epoch,
                "transition": transition, "error_type": type(exc).__name__,
            })
            raise
        logger.info("framework_worker_activity_wait_recorded", extra={
            "binding_id": owner.binding.binding_id, "task_id": owner.task_id,
            "attempt_id": owner.attempt_id, "owner_epoch": owner.owner_epoch,
            "wait_id": wait_id, "transition": transition, "event_id": event_id,
        })
        return event_id

    def _record_framework_worker_activity_wait_sync(self, owner, wait_id, transition):
        from src.runtime.framework_worker_activity import (
            WAIT_ACTIVITY_KEY, WAIT_EVENT_TYPES, capture_worker_activity_wait,
        )

        if transition not in WAIT_EVENT_TYPES:
            raise ValueError("Worker activity wait transition is unsupported")
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            assert_runtime_owner(cur, self._settings, owner, states=("running",))
            cur.execute(
                f"""SELECT task.*, attempt.status AS attempt_status,
                    attempt.worker_id AS attempt_worker_id
                FROM {self._tasks} AS task
                JOIN {self._attempts} AS attempt ON attempt.id=task.attempt_id
                WHERE task.id=%s AND task.session_id=%s AND task.attempt_id=%s
                FOR UPDATE OF task, attempt""",
                (owner.task_id, owner.binding.session_id, owner.attempt_id),
            )
            task = cur.fetchone()
            if task is None:
                raise ValueError("Worker activity wait task or attempt is no longer current")
            binding = RuntimeBinding.model_validate(task["runtime_binding"])
            if (binding != owner.binding or task["turn_id"] != owner.binding.turn_id
                or task["worker_id"] != owner.worker_id or task["attempt_worker_id"] != owner.worker_id
                or task["lease_token"] != owner.owner_token or task["status"] != "running"
                or task["attempt_status"] != "running"):
                raise ValueError("Worker activity wait differs from its active task and owner")
            cur.execute("SELECT clock_timestamp() AS observed_at")
            observed_at = cur.fetchone()["observed_at"]
            wait_boundary = capture_worker_activity_wait(task, wait_id=wait_id,
                transition=transition, owner_epoch=owner.owner_epoch, observed_at=observed_at)
            event_id = str(uuid4())
            event = ExecutionEvent(
                id=event_id,
                type=WAIT_EVENT_TYPES[transition],
                session_id=task["session_id"],
                timestamp=observed_at,
                request_id=task["request_id"],
                trace_id=task["trace_id"],
                turn_id=task["turn_id"],
                run_id=task.get("run_id"),
                run_item_id=task.get("run_item_id"),
                attempt_id=owner.attempt_id,
                worker_id=owner.worker_id,
                resource_id=task.get("resource_id"),
                payload={
                    "task_id": task["id"],
                    "turn_id": task["turn_id"],
                    "owner_epoch": owner.owner_epoch,
                    WAIT_ACTIVITY_KEY: wait_boundary,
                },
            )
            self._sessions.append_event_in_transaction(
                cur, task["session_id"], event, runtime_owner=owner,
            )
        return event_id

    async def ensure_framework_reconciliation(self, task_id):
        from src.runtime.framework_approval_recovery import FrameworkApprovalRecovery

        return await asyncio.to_thread(FrameworkApprovalRecovery(self).ensure, task_id)

    async def diagnose_framework_message(self, task_id: str, *, session_id: str):
        """Read recovery facts only; callers must supply their scoped Session."""
        from src.runtime.framework_message_diagnostics import FrameworkMessageDiagnostics

        return await asyncio.to_thread(FrameworkMessageDiagnostics(self).inspect, task_id, session_id)

    async def get_framework_message_stage(self, task_id: str, *, session_id: str):
        from src.runtime.framework_message_stages import FrameworkMessageStages

        return await asyncio.to_thread(FrameworkMessageStages(self).get, task_id, session_id)

    async def get_framework_graph_input_for_binding(self, binding):
        from src.runtime.framework_message_stages import FrameworkMessageStages

        return await asyncio.to_thread(FrameworkMessageStages(self).get_original_prepared_graph_input, binding)

    async def get_framework_message_stage_version(self, task_id: str, *, session_id: str):
        from src.runtime.framework_message_stages import FrameworkMessageStages

        return await asyncio.to_thread(FrameworkMessageStages(self).get_version, task_id, session_id)

    async def ensure_framework_message_recovery(self, task_id: str, *, native_reader=None):
        from src.runtime.framework_message_recovery import FrameworkMessageRecovery

        return await FrameworkMessageRecovery(self).ensure(task_id, native_reader=native_reader)

    async def list_session(
        self,
        session_id: str,
        *,
        pending_only: bool = False,
        limit: int = 100,
    ) -> list[AgentTaskExecution]:
        return await asyncio.to_thread(self._list_sync, session_id, pending_only, limit)

    async def list_children(self, parent_task_id: str) -> list[AgentTaskRecord]:
        return await asyncio.to_thread(self._list_children_sync, parent_task_id)

    async def list_settled_children_needing_resume(self, *, limit: int = 50) -> list[AgentTaskExecution]:
        return await asyncio.to_thread(self._list_settled_children_needing_resume_sync, limit)

    async def set_result_payload(
        self,
        task_id: str,
        *,
        attempt_id: str | None,
        fencing_token: int | None,
        payload: dict,
    ) -> bool:
        return await asyncio.to_thread(
            self._set_result_payload_sync,
            task_id,
            attempt_id,
            fencing_token,
            payload,
        )

    async def cancel_unstarted_children(self, parent_task_id: str) -> int:
        return await asyncio.to_thread(self._cancel_unstarted_children_sync, parent_task_id)

    async def reap_expired_children(
        self,
        *,
        now: datetime,
        timeout_seconds: int,
    ) -> list[dict]:
        """Reap stalled claimed work; queue wait and live leases are not timeout."""
        return await asyncio.to_thread(self._reap_expired_children_sync, now, timeout_seconds)

    async def claim(self, task_id: str, *, worker_id: str,
                    expected_binding: RuntimeBinding | None = None,
                    framework_capabilities=None, check_model_ledger=False) -> AgentTaskExecution:
        return await self._claim_execution(task_id, worker_id, expected_binding, framework_capabilities, check_model_ledger)

    async def _claim_execution(self, task_id, worker_id, expected_binding, framework_capabilities, check_model_ledger,
                               case_command=None):
        try:
            return await asyncio.to_thread(self._claim_sync, task_id, worker_id, expected_binding,
                framework_capabilities, check_model_ledger, case_command)
        except DBAPIError as exc:
            if expected_binding is None or getattr(exc.orig, "sqlstate", None) != "55P03":
                raise
            logger.warning("framework_owner_lock_busy", extra={
                "task_id": task_id, "binding_id": expected_binding.binding_id, "worker_id": worker_id})
            raise TaskDeferred("Framework owner lock is busy") from exc

    async def renew_framework_execution(self, task: AgentTaskExecution, lease_seconds: int) -> bool:
        return await asyncio.to_thread(self._renew_framework_execution_sync, task, lease_seconds)

    async def claim_controlled_case(self, delivery, *, worker_id: str, framework_capabilities) -> AgentTaskExecution:
        """Dedicated formal claim; composing the Dispatcher never enables its writer."""
        command = framework_capabilities.require_command_format(delivery)
        try:
            task = await self._claim_execution(command.task_id, worker_id,
                command.runtime_binding, framework_capabilities, True, command)
        except asyncio.CancelledError:
            logger.warning("controlled_case_claim_waiter_cancelled", extra={"task_id": command.task_id,
                "binding_id": command.runtime_binding.binding_id, "recovery_reason": "claim_receipt_unknown"})
            raise
        except Exception as exc:
            logger.warning("controlled_case_claim_rejected", extra={"task_id": command.task_id,
                "binding_id": command.runtime_binding.binding_id, "error_type": type(exc).__name__})
            raise
        logger.info("controlled_case_claim_observed", extra={"task_id": task.id, "attempt_id": task.attempt_id,
            "binding_id": command.runtime_binding.binding_id, "status": task.status,
            "execution_id": command.case_execution_reference.run_item_execution_attempt_id})
        return task

    async def begin(
        self,
        task: AgentTaskExecution,
        *,
        resource_id: str | None = None,
        fencing_token: int | None = None,
    ):
        # Non-case callers keep None. A formal case receives the independently
        # verified durable input only after its original running intent commits.
        return await asyncio.to_thread(
            self._transition_sync,
            task,
            "running",
            None,
            None,
            resource_id,
            fencing_token,
        )

    async def interrupt(self, session_id: str, *, reason: str = "User requested task interruption", source: str = "user") -> bool:
        return await asyncio.to_thread(self._interrupt_sync, session_id, reason, source)

    async def interrupt_requested(self, task_id: str) -> bool:
        return await asyncio.to_thread(self._read_interrupt_sync, task_id)

    async def pause(self, session_id: str, *, reason: str = "", source: str = "user") -> bool:
        return await asyncio.to_thread(self._pause_sync, session_id, reason, source)

    async def pause_request(self, task_id: str) -> tuple[bool, str]:
        return await asyncio.to_thread(self._read_pause_sync, task_id)

    async def defer(self, task: AgentTaskExecution, reason: str):
        await asyncio.to_thread(
            self._transition_sync,
            task,
            "waiting_resource",
            None,
            reason,
            None,
            None,
        )

    async def finish(
        self,
        task: AgentTaskExecution,
        *,
        status: str,
        result_status=None,
        error_code=None,
    ):
        if status not in TERMINAL_AGENT_TASK_STATUSES:
            raise ValueError("Agent task finish requires a terminal status")
        await asyncio.to_thread(
            self._transition_sync,
            task,
            status,
            result_status,
            error_code,
            None,
            None,
        )

    def _initialize_sync(self):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(f"""CREATE TABLE IF NOT EXISTS {self._tasks} (
                id TEXT PRIMARY KEY, sequence BIGSERIAL NOT NULL,
                session_id TEXT NOT NULL REFERENCES {self._session_table}(id) ON DELETE CASCADE,
                operation TEXT NOT NULL DEFAULT 'message',
                turn_id TEXT NOT NULL, project_id TEXT,
                request_id TEXT NOT NULL, trace_id TEXT NOT NULL,
                run_id TEXT, run_item_id TEXT, priority INTEGER NOT NULL DEFAULT 50,
                idempotency_key TEXT NOT NULL, input_hash TEXT NOT NULL,
                input_payload JSONB NOT NULL, user_message_id TEXT,
                reference_id TEXT,
                status TEXT NOT NULL DEFAULT 'queued', attempt_id TEXT, attempt_no INTEGER NOT NULL DEFAULT 0,
                worker_id TEXT, lease_token TEXT, resource_id TEXT, fencing_token BIGINT,
                waiting_reason TEXT, result_status TEXT, error_code TEXT,
                runtime_binding JSONB,
                interrupt_requested BOOLEAN NOT NULL DEFAULT FALSE,
                pause_requested BOOLEAN NOT NULL DEFAULT FALSE,
                pause_reason TEXT,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(), updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                UNIQUE(session_id, idempotency_key)
            )""")
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS {self._tasks}_session_idx "
                f"ON {self._tasks}(session_id, sequence)"
            )
            cur.execute(
                f"ALTER TABLE {self._tasks} DROP CONSTRAINT IF EXISTS "
                f"{self._tasks}_turn_id_key"
            )
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS {self._tasks}_session_turn_idx "
                f"ON {self._tasks}(session_id, turn_id)"
            )
            # The feature may have initialized its tables during development
            # before the complete TaskEnvelope fields were added.
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS run_id TEXT")
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS run_item_id TEXT")
            cur.execute(
                f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS "
                "priority INTEGER NOT NULL DEFAULT 50"
            )
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS resource_id TEXT")
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS fencing_token BIGINT")
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS pause_requested BOOLEAN NOT NULL DEFAULT FALSE")
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS pause_reason TEXT")
            cur.execute(
                f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS "
                "operation TEXT NOT NULL DEFAULT 'message'"
            )
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS reference_id TEXT")
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS runtime_binding JSONB")
            cur.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {self._tasks}_v2_initial_turn_idx "
                f"ON {self._tasks}(session_id,turn_id) WHERE runtime_binding IS NOT NULL AND operation='message'")
            cur.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS {self._tasks}_v2_approval_idx "
                f"ON {self._tasks}(session_id,reference_id) "
                "WHERE runtime_binding IS NOT NULL AND operation='approval_resume'")
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS parent_task_id TEXT")
            cur.execute(f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS root_trace_id TEXT")
            cur.execute(
                f"ALTER TABLE {self._tasks} ADD COLUMN IF NOT EXISTS result_payload JSONB"
            )
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS {self._tasks}_parent_idx "
                f"ON {self._tasks}(parent_task_id) WHERE parent_task_id IS NOT NULL"
            )
            cur.execute(
                f"CREATE INDEX IF NOT EXISTS {self._tasks}_settled_child_idx "
                f"ON {self._tasks}(updated_at, sequence) "
                "WHERE operation='coordinator_child' "
                "AND status IN ('completed','paused','failed','cancelled','interrupted') "
                "AND result_payload IS NOT NULL"
            )
            cur.execute(f"ALTER TABLE {self._tasks} ALTER COLUMN user_message_id DROP NOT NULL")
            cur.execute(f"""CREATE TABLE IF NOT EXISTS {self._attempts} (
                id TEXT PRIMARY KEY, task_id TEXT NOT NULL REFERENCES {self._tasks}(id) ON DELETE CASCADE,
                attempt_no INTEGER NOT NULL, worker_id TEXT NOT NULL, lease_token TEXT NOT NULL,
                status TEXT NOT NULL, error_code TEXT, started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                finished_at TIMESTAMPTZ, UNIQUE(task_id, attempt_no)
            )""")
            initialize_runtime_owners(cur, self._settings)
            initialize_framework_approvals(cur, self._settings)
            from src.runtime.framework_message_stages import initialize_message_stages

            initialize_message_stages(cur, self._settings)

    def _submit_sync(self, command, payload, message, idempotency_key):
        serialized = payload.model_dump(mode="json")
        effective_key = self._idempotency_key("message", idempotency_key)
        content_hash = self._input_hash("message", serialized)
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            row = self._submit_message_in_transaction(
                cur,
                command,
                payload,
                message,
                effective_key=effective_key,
                content_hash=content_hash,
                idempotency_input_hash=content_hash,
            )
        return AgentTaskRecord.model_validate(row)

    def _submit_v2_sync(self, command, payload, message, idempotency_key, model_budget=None):
        if command.operation != "message" or command.task_type != "agent_turn":
            raise ValueError("v2 message submission supports only message agent_turn commands")
        serialized = payload.model_dump(mode="json")
        binding = command.runtime_binding
        if model_budget is not None:
            model_budget = FrameworkModelBudget.model_validate(model_budget.model_dump())
        content_hash = self._v2_input_hash(serialized, binding, model_budget)
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            row = self._submit_message_in_transaction(
                cur,
                command,
                payload,
                message,
                effective_key=self._idempotency_key("message_v2", idempotency_key),
                content_hash=content_hash,
                runtime_binding=binding,
                stream=self._settings.orchestration.agent_task_v2_stream,
                model_budget=model_budget,
            )
        if model_budget is not None:
            logger.info("framework_model_budget_admitted", extra={"binding_id": binding.binding_id,
                "task_id": row["id"], "max_calls": model_budget.max_calls, "max_tokens": model_budget.max_tokens,
                "deadline_at": model_budget.deadline_at})
        return AgentTaskRecord.model_validate(row)

    def _submit_prepared_message_sync(self, command, payload, message, idempotency_key, prepare):
        if command.operation != "message" or command.task_type != "agent_turn":
            raise ValueError("Prepared admission supports only message agent_turn commands")
        effective_key = self._idempotency_key("message", idempotency_key)
        content_hash = self._input_hash("message", payload.model_dump(mode="json"))
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            self._lock_session(cur, command.session_id)
            row = self._find_idempotent(cur, command.session_id, effective_key, content_hash, message_intent=True)
            if row is not None:
                logger.info("agent_message_admission_reused", extra={
                    "session_id": command.session_id, "task_id": row["id"], "turn_id": row["turn_id"]})
                return AgentTaskRecord.model_validate(row)
            prepared = prepare()
            binding, budget = None, None
            if prepared is not None:
                try:
                    binding = RuntimeBinding.model_validate(prepared.binding.model_dump(mode="json", warnings="error"))
                    budget = FrameworkModelBudget.model_validate(prepared.model_budget.model_dump(mode="json", warnings="error"))
                    if binding.release_reference is None or budget.root_configuration(binding.model_config_fingerprint) is None:
                        raise ValueError("Prepared admission requires release and model materials")
                    command = AgentTaskCommandV2.model_validate({**command.model_dump(mode="json"),
                        "schema_version": 2, "runtime_binding": binding})
                except Exception as exc:
                    logger.warning("agent_message_prepared_values_invalid", extra={
                        "session_id": command.session_id, "task_id": command.task_id, "error_type": type(exc).__name__})
                    raise ValueError("Prepared message binding or budget is invalid") from None
            # API retry identity is the original payload, while execution must
            # retain submit_v2's sealed binding+budget digest. Never replace
            # the execution proof with the looser request idempotency hash.
            execution_hash = self._v2_input_hash(payload.model_dump(mode="json"), binding, budget) if binding else content_hash
            row = self._submit_message_in_transaction(cur, command, payload, message,
                effective_key=effective_key, content_hash=execution_hash, idempotency_input_hash=content_hash,
                runtime_binding=binding, model_budget=budget,
                stream=self._settings.orchestration.agent_task_v2_stream if binding else None)
        logger.info("agent_message_admission_committed", extra={
            "session_id": command.session_id, "task_id": row["id"], "turn_id": row["turn_id"],
            "binding_id": binding.binding_id if binding else None, "schema_version": command.schema_version})
        return AgentTaskRecord.model_validate(row)

    def _submit_message_in_transaction(
        self,
        cur,
        command,
        payload,
        message,
        *,
        effective_key,
        content_hash,
        runtime_binding: RuntimeBinding | None = None,
        stream: str | None = None,
        model_budget: FrameworkModelBudget | None = None,
        idempotency_input_hash: str | None = None,
    ):
        session = self._lock_session(cur, command.session_id)
        if runtime_binding is not None:
            try:
                register_runtime_binding(cur, self._settings, runtime_binding)
                if model_budget is not None:
                    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

                    PostgresFrameworkModelCalls(self._settings).freeze_submission(cur, runtime_binding, model_budget)
            except ValueError as exc:
                raise AgentSubmissionConflict(str(exc)) from exc
        existing = self._find_idempotent(
            cur,
            command.session_id,
            effective_key,
            idempotency_input_hash if idempotency_input_hash is not None else content_hash,
            message_intent=idempotency_input_hash is not None,
        )
        if existing:
            return existing
        if runtime_binding is not None:
            cur.execute(f"SELECT id FROM {self._tasks} WHERE session_id=%s AND turn_id=%s "
                "AND runtime_binding IS NOT NULL AND operation='message'", (command.session_id, command.turn_id))
            if cur.fetchone() is not None:
                raise AgentSubmissionConflict("Runtime binding already has its initial message task")
        if command.operation == "coordinator_child":
            self._assert_coordinator_child_bounds(cur, command)
        if session["project_id"] != command.project_id:
            raise AgentSubmissionConflict("Session project changed before submission")
        control = (session.get("metadata") or {}).get("control") or {}
        if not isinstance(control, dict):
            control = {}
        if session["status"] == "paused" or control.get("control_state") == "pause_requested":
            raise AgentSubmissionConflict(
                "Session is paused or its pause is pending; resume its checkpoint before submitting new work"
            )
        cur.execute(
            f"SELECT id FROM {self._tasks} WHERE session_id=%s "
            "AND status IN ('queued','waiting_resource','claimed','running') LIMIT 1",
            (command.session_id,),
        )
        pending = cur.fetchone()
        if (pending or session["status"] in {"running", "waiting_approval", "paused", "interrupted"}) and (
            payload.submit_mode not in {"queued", "enqueue", "background"}
            and not payload.interrupt_if_busy
        ):
            raise AgentSubmissionConflict(
                "Session has pending work; queue a new turn or resume the paused/interrupted turn"
            )
        cur.execute(f"""INSERT INTO {self._tasks}
            (id,session_id,operation,turn_id,project_id,request_id,trace_id,run_id,run_item_id,
             priority,idempotency_key,input_hash,input_payload,user_message_id,reference_id,
             parent_task_id,root_trace_id,runtime_binding)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s::jsonb) RETURNING *""",
            (
                command.task_id,
                command.session_id,
                command.operation,
                command.turn_id,
                command.project_id,
                command.request_id,
                command.trace_id,
                command.run_id,
                command.run_item_id,
                command.priority,
                effective_key,
                content_hash,
                json.dumps(payload.model_dump(mode="json"), ensure_ascii=False),
                message.id,
                command.reference_id,
                command.parent_task_id,
                command.root_trace_id,
                json.dumps(
                    runtime_binding.model_dump(mode="json"), ensure_ascii=False
                ) if runtime_binding else None,
            ))
        row = cur.fetchone()
        if runtime_binding is not None:
            from src.runtime.framework_message_stages import admit_message_stage

            admit_message_stage(cur, self._settings, row)
        if payload.interrupt_if_busy:
            from src.runtime.framework_task_control import FrameworkTaskControl

            if not FrameworkTaskControl(self).interrupt_in_transaction(cur, session,
                reason="Follow-up input requested interruption", source="followup", exclude_task_id=command.task_id):
                cur.execute(
                    f"UPDATE {self._tasks} SET interrupt_requested=TRUE "
                    "WHERE session_id=%s AND status IN ('claimed','running')",
                    (command.session_id,),
                )
        cur.execute(f"""INSERT INTO {self._settings.database.postgres_message_table}
            (id,session_id,role,content,created_at,metadata,message_sequence)
            VALUES (%s,%s,%s,%s,%s,%s::jsonb,DEFAULT)""",
            (message.id, command.session_id, message.role.value, message.content, message.created_at,
             json.dumps(message.metadata, ensure_ascii=False)))
        cur.execute(
            f"SELECT count(*) AS count FROM {self._tasks} WHERE session_id=%s "
            "AND status IN ('queued','waiting_resource','claimed')",
            (command.session_id,),
        )
        queue_depth = cur.fetchone()["count"]
        self._event(
            cur,
            row,
            "input.queued",
            {
                "queue_entry_id": row["id"],
                "queued_turn_id": row["turn_id"],
                "busy_status": session["status"],
                "queue_depth": queue_depth,
                "queue_behavior": "enqueue_if_busy",
                "queue": stream or self._settings.orchestration.agent_task_stream,
                "source": payload.source,
            },
        )
        cur.execute(f"""INSERT INTO {self._settings.database.postgres_task_outbox_table}
            (event_key,stream,payload) VALUES (%s,%s,%s::jsonb)""",
            (
                f"{command.task_type}:{command.task_id}",
                stream or self._settings.orchestration.agent_task_stream,
                command.model_dump_json(),
            ))
        return row

    def _assert_coordinator_child_bounds(self, cur, command):
        if not command.parent_task_id:
            raise ValueError("coordinator_parent_task_id_required")
        # Serialize sibling submissions across child sessions. The limit is
        # simultaneous unfinished children, not the parent's lifetime total.
        cur.execute(
            f"SELECT id FROM {self._tasks} WHERE id=%s FOR UPDATE",
            (command.parent_task_id,),
        )
        if cur.fetchone() is None:
            raise ValueError("coordinator_parent_not_found")
        cur.execute(
            f"""WITH RECURSIVE chain AS (
                SELECT id, parent_task_id, 1 AS chain_depth, ARRAY[id] AS chain_path,
                    FALSE AS chain_cycle
                FROM {self._tasks} WHERE id=%s
                UNION ALL
                SELECT node.id, node.parent_task_id, chain.chain_depth + 1,
                    chain.chain_path || node.id, node.id = ANY(chain.chain_path)
                FROM {self._tasks} AS node JOIN chain ON node.id = chain.parent_task_id
                WHERE NOT chain.chain_cycle
            ) SELECT COALESCE(MAX(chain_depth), 0) AS chain_depth,
                COALESCE(BOOL_OR(chain_cycle), FALSE) AS chain_cycle FROM chain""",
            (command.parent_task_id,),
        )
        ancestors = cur.fetchone()
        if ancestors["chain_cycle"]:
            raise ValueError("coordinator_parent_cycle")
        if ancestors["chain_depth"] == 0:
            raise ValueError("coordinator_parent_not_found")
        if ancestors["chain_depth"] + 1 > self.MAX_COORDINATOR_DEPTH:
            raise ValueError("coordinator_depth_exceeded")
        cur.execute(
            f"SELECT count(*) AS count FROM {self._tasks} WHERE parent_task_id=%s "
            "AND status IN ('queued','waiting_resource','claimed','running',"
            "'waiting_children','coordinator_resuming')",
            (command.parent_task_id,),
        )
        if cur.fetchone()["count"] >= self._settings.orchestration.coordinator_max_workers:
            raise ValueError("coordinator_child_limit_exceeded")

    def _submit_resume_sync(self, command, payload, idempotency_key):
        if command.operation != "manual_resume" or not command.reference_id:
            raise ValueError("Manual resume command requires its checkpoint reference")
        serialized = payload.model_dump(mode="json")
        effective_key = self._idempotency_key("manual_resume", idempotency_key)
        content_hash = self._resume_input_hash(serialized, reference_id=command.reference_id)
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            session = self._lock_session(cur, command.session_id)
            existing = self._find_idempotent(
                cur,
                command.session_id,
                effective_key,
                content_hash,
            )
            if existing:
                return AgentTaskRecord.model_validate(existing)
            if session["project_id"] != command.project_id:
                raise AgentSubmissionConflict("Session project changed before submission")
            cur.execute(
                f"SELECT id FROM {self._tasks} WHERE session_id=%s "
                "AND status IN ('queued','waiting_resource','claimed','running') LIMIT 1",
                (command.session_id,),
            )
            if cur.fetchone():
                raise AgentSubmissionConflict("Session already has pending Agent work")
            snapshot = self._latest_snapshot(cur, command.session_id)
            self._assert_resume_checkpoint(
                session,
                snapshot,
                reference_id=command.reference_id,
                turn_id=command.turn_id,
            )
            cur.execute(
                f"""INSERT INTO {self._tasks}
                (id,session_id,operation,turn_id,project_id,request_id,trace_id,run_id,run_item_id,
                 priority,idempotency_key,input_hash,input_payload,user_message_id,reference_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,NULL,%s) RETURNING *""",
                (
                    command.task_id,
                    command.session_id,
                    command.operation,
                    command.turn_id,
                    command.project_id,
                    command.request_id,
                    command.trace_id,
                    command.run_id,
                    command.run_item_id,
                    command.priority,
                    effective_key,
                    content_hash,
                    json.dumps(serialized, ensure_ascii=False),
                    command.reference_id,
                ),
            )
            row = cur.fetchone()
            self._event(
                cur,
                row,
                "runtime.resume_queued",
                {
                    "snapshot_id": command.reference_id,
                    "source": payload.source,
                    "reason": payload.reason or "Manual resume requested.",
                    "queue": self._settings.orchestration.agent_task_stream,
                },
            )
            cur.execute(
                f"""INSERT INTO {self._settings.database.postgres_task_outbox_table}
                (event_key,stream,payload) VALUES (%s,%s,%s::jsonb)""",
                (
                    f"agent_turn:{command.task_id}",
                    self._settings.orchestration.agent_task_stream,
                    command.model_dump_json(),
                ),
            )
        return AgentTaskRecord.model_validate(row)

    def _submit_resume_v2_sync(self, command, payload, idempotency_key, *, verified_tools):
        """Admit a bound native pause continuation without rebuilding its input.

        Public resume routing and direct v2 callers share this admission. The
        read-only routing context is advisory; all original identities are
        rechecked here before this transaction creates the task and Outbox.
        """
        from src.runtime.framework_message_stages import (
            FrameworkMessageStageRecoveryRequired,
            message_stage_table,
            validate_message_stage,
        )
        from src.schemas.framework_graph_input import (
            FRAMEWORK_PAUSE_VERSION,
            FRAMEWORK_PAUSE_VERSION_KEY,
            FRAMEWORK_APPROVAL_PAUSE_VERSION, FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY,
            FrameworkNativePause,
            FrameworkPreparedGraphInputAsset,
            FrameworkPauseResumeIntent,
            FrameworkProjectionIdentity,
            parse_graph_input_asset,
        )

        binding = command.runtime_binding
        if (command.operation != "manual_resume" or command.task_type != "agent_turn"
            or command.session_id != binding.session_id or command.turn_id != binding.turn_id
            or not command.reference_id or not command.parent_task_id):
            raise ValueError("Framework resume command identity is invalid")
        serialized = payload.model_dump(mode="json")
        effective_key = self._idempotency_key("manual_resume", idempotency_key)
        content_hash = self._resume_input_hash(serialized, reference_id=command.reference_id,
            binding=binding, parent_task_id=command.parent_task_id)
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            session = self._lock_session(cur, command.session_id)
            existing = self._find_idempotent(cur, command.session_id, effective_key, content_hash)
            if existing:
                return AgentTaskRecord.model_validate(existing)
            if session["project_id"] != command.project_id or session["status"] != "paused" or session["lease_active"]:
                raise AgentSubmissionConflict("Framework pause is no longer available for resume")
            owner = lock_owner_row(cur, self._settings, binding)
            cur.execute(
                f"SELECT * FROM {self._tasks} WHERE id=%s AND session_id=%s FOR UPDATE",
                (command.parent_task_id, command.session_id),
            )
            predecessor = cur.fetchone()
            if (predecessor is None or predecessor["operation"] not in PAUSE_PREDECESSORS
                or predecessor["status"] != "paused" or predecessor["turn_id"] != binding.turn_id
                or predecessor["runtime_binding"] != binding.model_dump(mode="json")
                or owner["task_id"] != predecessor["id"] or owner["attempt_id"] != predecessor["attempt_id"]
                or owner["execution_state"] != "paused"):
                raise AgentSubmissionConflict("Framework pause predecessor or owner changed before resume")
            if command.trace_id != predecessor["trace_id"] or command.project_id != predecessor["project_id"]:
                raise AgentSubmissionConflict("Framework resume differs from the original turn scope")
            if predecessor["operation"] == "manual_resume":
                try:
                    previous_input = FrameworkManualResumeTaskInput.model_validate(predecessor["input_payload"])
                    origin_task_id = previous_input.continuation.origin_task_id
                    if (previous_input.continuation.predecessor_task_id != predecessor["parent_task_id"]
                        or previous_input.continuation.projection_identity.binding != binding
                        or previous_input.continuation.projection_identity.snapshot_id != command.reference_id):
                        raise ValueError("previous pause resume lineage changed")
                except (ValidationError, ValueError) as exc:
                    raise AgentSubmissionConflict("Framework pause predecessor lineage requires reconciliation") from exc
            elif predecessor["operation"] == "message_recover":
                origin_task_id = predecessor["reference_id"]
            elif predecessor["operation"] in APPROVAL_EXECUTIONS:
                origin_task_id = None
            else:
                origin_task_id = predecessor["id"]
            cur.execute(
                f"SELECT record FROM {message_stage_table(self._settings)} WHERE binding_id=%s FOR SHARE",
                (binding.binding_id,),
            )
            stage_row = cur.fetchone()
            if stage_row is None:
                raise AgentSubmissionConflict("Framework pause has no original message stage")
            try:
                stage = validate_message_stage(stage_row["record"])
                if predecessor["operation"] in APPROVAL_EXECUTIONS:
                    if predecessor["operation"] == "approval_recover":
                        require_successor_lineage(cur, self._settings, predecessor)
                    origin_task_id = stage.task_id
                prepared = parse_graph_input_asset((stage.source_manifest or {}).get("graph_input_asset"))
                snapshot = self._latest_snapshot(cur, command.session_id)
                snapshot_state = (snapshot or {}).get("graph_state") or {}
                pause_value = (snapshot_state.get("pending_turn") or {}).get("native_pause")
                pause = FrameworkNativePause.model_validate(pause_value)
                from src.runtime.framework_message_recovery import require_paused_message_lineage

                require_paused_message_lineage(cur, self, stage, predecessor, binding, pause)
                if "paused_runtime_result_asset" in stage.source_manifest:
                    from src.runtime.framework_application_projection import require_paused_application_commit

                    # Authenticate the published snapshot before using its tool slots to select objects.
                    proof = require_paused_application_commit(cur, self._settings, session, binding, stage)
                    if proof.snapshot_id != command.reference_id:
                        raise AgentSubmissionConflict("Framework resume requires the committed pause snapshot")
            except (KeyError, TypeError, ValueError, ValidationError, FrameworkMessageStageRecoveryRequired) as exc:
                raise AgentSubmissionConflict("Framework pause snapshot or frozen input requires reconciliation") from exc
            pause_wire = pause.model_dump(mode="json")
            if not pause.matches_subagent_topology(prepared, stage.schema_version):
                raise AgentSubmissionConflict("Subagent pause has no frozen stage61 preparation")
            if pause.schema_version == 2 and (stage.schema_version < 39
                or prepared.feature_flags.get("framework_approval_checkpoint_pause_version") != 1):
                raise AgentSubmissionConflict("Approval checkpoint pause has no frozen stage39 preparation")
            if (snapshot is None or snapshot["id"] != command.reference_id or snapshot["stage"] != "paused"
                or stage is None or stage.task_id != origin_task_id
                or stage.binding_id != binding.binding_id or stage.phase != "runtime_submitted"
                or "runtime_result_asset" in (stage.source_manifest or {})
                or not isinstance(prepared, FrameworkPreparedGraphInputAsset)
                or prepared.session_id != binding.session_id or prepared.turn_id != binding.turn_id
                or prepared.runtime_preparation.identity.binding != binding
                or prepared.feature_flags.get(FRAMEWORK_PAUSE_VERSION_KEY) != FRAMEWORK_PAUSE_VERSION
                or prepared.runtime_preparation.initial_state.get("context_bundle", {}).get(FRAMEWORK_PAUSE_VERSION_KEY)
                    != FRAMEWORK_PAUSE_VERSION
                or snapshot_state.get("turn_id") != binding.turn_id
                or snapshot_state.get("context_bundle", {}).get("runtime_binding") != binding.model_dump(mode="json")
                or (snapshot_state.get("pending_turn") or {}).get("turn_id") != binding.turn_id
                or (snapshot_state.get("pending_turn") or {}).get("native_pause") != pause_wire
                or (snapshot_state.get("model_response_summary") or {}).get("native_pause") != pause_wire
                or (((session.get("metadata") or {}).get("pending_turn") or {}).get("turn_id") != binding.turn_id)
                or (((session.get("metadata") or {}).get("pending_turn") or {}).get("context_bundle", {})
                    .get("runtime_binding") != binding.model_dump(mode="json"))
                or (((session.get("metadata") or {}).get("pending_turn") or {}).get("native_pause") != pause_wire)):
                raise AgentSubmissionConflict("Framework pause checkpoint differs from its frozen turn identity")
            cur.execute(
                f"SELECT id FROM {self._tasks} WHERE session_id=%s AND status IN "
                "('queued','waiting_resource','claimed','running') LIMIT 1",
                (command.session_id,),
            )
            if cur.fetchone() is not None:
                raise AgentSubmissionConflict("Session already has pending Agent work")
            cur.execute(
                f"SELECT * FROM {self._tasks} WHERE session_id=%s AND operation='manual_resume' "
                "AND parent_task_id=%s AND reference_id=%s LIMIT 1",
                (command.session_id, command.parent_task_id, command.reference_id),
            )
            prior = cur.fetchone()
            if prior is not None:
                if prior["input_hash"] == content_hash:
                    return AgentTaskRecord.model_validate(prior)
                raise AgentSubmissionConflict("Framework pause already has a different resume request")
            from src.runtime.framework_tool_materials import invocation_objects_to_verify

            pending = invocation_objects_to_verify(cur, self._settings, binding, snapshot_state, verified_tools)
            if pending is not None:
                return pending
            projection_identity = FrameworkProjectionIdentity(binding=binding,
                assistant_message_id=f"assistant:{uuid4()}", snapshot_id=f"snapshot:{uuid4()}",
                snapshot_version=snapshot["version"] + 1, snapshot_created_at=datetime.now(timezone.utc))
            continuation = FrameworkPauseResumeIntent(schema_version=1, origin_task_id=origin_task_id,
                predecessor_task_id=predecessor["id"], snapshot_id=snapshot["id"],
                snapshot_version=snapshot["version"], native_pause=pause, projection_identity=projection_identity)
            task_payload = FrameworkManualResumeTaskInput(request=payload, continuation=continuation).model_dump(mode="json")
            cur.execute(
                f"""INSERT INTO {self._tasks}
                (id,session_id,operation,turn_id,project_id,request_id,trace_id,run_id,run_item_id,
                 priority,idempotency_key,input_hash,input_payload,user_message_id,reference_id,parent_task_id,
                 root_trace_id,runtime_binding)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,NULL,%s,%s,%s,%s::jsonb) RETURNING *""",
                (command.task_id, command.session_id, command.operation, command.turn_id, command.project_id,
                    command.request_id, command.trace_id, command.run_id, command.run_item_id, command.priority,
                    effective_key, content_hash, json.dumps(task_payload, ensure_ascii=False), command.reference_id,
                    command.parent_task_id, command.root_trace_id,
                    json.dumps(binding.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)),
            )
            row = cur.fetchone()
            self._event(cur, row, "runtime.resume_queued", {
                "snapshot_id": command.reference_id, "source": payload.source,
                "reason": payload.reason or "Manual resume requested.",
                "binding_id": binding.binding_id, "predecessor_task_id": command.parent_task_id,
                "queue": self._settings.orchestration.agent_task_v2_stream,
            })
            cur.execute(
                f"INSERT INTO {self._settings.database.postgres_task_outbox_table} "
                "(event_key,stream,payload) VALUES (%s,%s,%s::jsonb)",
                (f"agent_turn:{command.task_id}", self._settings.orchestration.agent_task_v2_stream,
                    command.model_dump_json()),
            )
        logger.info("framework_pause_resume_admitted", extra={
            "task_id": command.task_id, "session_id": binding.session_id,
            "turn_id": binding.turn_id, "binding_id": binding.binding_id,
            "predecessor_task_id": command.parent_task_id, "snapshot_id": command.reference_id,
        })
        return AgentTaskRecord.model_validate(row)

    def _submit_new_session_sync(
        self,
        session,
        created_event,
        command,
        payload,
        message,
        idempotency_key,
        submission_payload,
    ):
        if command.operation != "message" or command.session_id != session.id:
            raise ValueError("New-session Agent command identity is invalid")
        effective_key = self._idempotency_key("headless", idempotency_key)
        content_hash = self._input_hash("headless", submission_payload)
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            inserted = self._sessions.create_session_in_transaction(cur, session)
            self._lock_session(cur, session.id)
            existing = self._find_idempotent(
                cur,
                session.id,
                effective_key,
                content_hash,
            )
            if existing:
                return AgentTaskRecord.model_validate(existing)
            if not inserted:
                raise AgentSubmissionConflict(
                    "Headless submission ID already belongs to a different request"
                )
            self._sessions.append_event_in_transaction(
                cur,
                session.id,
                created_event,
            )
            row = self._submit_message_in_transaction(
                cur,
                command,
                payload,
                message,
                effective_key=effective_key,
                content_hash=content_hash,
            )
        return AgentTaskRecord.model_validate(row)

    def _submit_approval_sync(self, command, approval_id, payload, idempotency_key):
        if command.operation != "approval_resume" or command.reference_id != approval_id:
            raise ValueError("Approval command identity is invalid")
        decision_payload = payload.model_dump(mode="json")
        if not payload.client_request_id:
            # Without an explicit client key, the approval itself is the
            # idempotency boundary. A repeated click may carry a different
            # explanatory reason but must not create a second continuation.
            decision_payload = {"decision": payload.decision.value}
        effective_key = self._idempotency_key("approval_resume", idempotency_key)
        content_hash = self._input_hash(
            "approval_resume",
            decision_payload,
            reference_id=approval_id,
        )
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            session = self._lock_session(cur, command.session_id)
            existing = self._find_idempotent(
                cur,
                command.session_id,
                effective_key,
                content_hash,
            )
            if existing:
                return AgentTaskRecord.model_validate(existing)
            if session["status"] != "waiting_approval":
                raise AgentSubmissionConflict(
                    "Session is not waiting for an approval continuation"
                )
            # Bound approvals use the separate v2 command/decision transaction.
            # A direct legacy store caller cannot bypass that routing contract.
            pending = (session.get("metadata") or {}).get("pending_turn") or {}
            if (pending.get("context_bundle") or {}).get("runtime_binding") is not None:
                raise AgentSubmissionConflict("Framework-bound approval requires a v2 continuation")
            cur.execute(
                f"SELECT * FROM {self._settings.database.postgres_approval_table} "
                "WHERE id=%s AND session_id=%s FOR UPDATE",
                (approval_id, command.session_id),
            )
            approval_row = cur.fetchone()
            if approval_row is None:
                raise KeyError(approval_id)
            if approval_row["status"] != ToolApprovalStatus.pending.value:
                raise AgentSubmissionConflict(f"Approval already resolved: {approval_id}")
            metadata = approval_row.get("metadata") or {}
            if (
                metadata.get("approval_type") == "ui_recording"
                or metadata.get("source") == "test_run_case_execution"
                or metadata.get("proxy_child_session_id")
            ):
                raise AgentSubmissionConflict(
                    "This approval type must use its dedicated approval endpoint"
                )
            approval = ToolApprovalRequest(
                id=str(approval_row["id"]),
                session_id=str(approval_row["session_id"]),
                tool_key=str(approval_row["tool_key"]),
                tool_name=str(approval_row["tool_name"]),
                reason=str(approval_row["reason"]),
                status=ToolApprovalStatus(payload.decision.value),
                created_at=approval_row["created_at"],
                resolved_at=datetime.now(timezone.utc),
                decision_note=payload.reason,
                metadata=metadata,
            )
            cur.execute(
                f"""UPDATE {self._settings.database.postgres_approval_table}
                SET status=%s,resolved_at=%s,decision_note=%s
                WHERE id=%s AND session_id=%s""",
                (
                    payload.decision.value,
                    approval.resolved_at,
                    payload.reason,
                    approval_id,
                    command.session_id,
                ),
            )
            cur.execute(
                f"""UPDATE {self._settings.database.postgres_session_table}
                SET metadata = metadata || jsonb_build_object(
                    'control', COALESCE(metadata->'control','{{}}'::jsonb) ||
                        jsonb_build_object(
                            'control_state','queued',
                            'is_interrupted',false,
                            'is_resumable',false,
                            'last_approval_id',%s::text
                        )
                ), updated_at=NOW(), state_revision=state_revision+1
                WHERE id=%s""",
                (approval_id, command.session_id),
            )
            input_payload = {
                "approval": approval.model_dump(mode="json"),
                "decision": decision_payload,
            }
            cur.execute(
                f"""INSERT INTO {self._tasks}
                (id,session_id,operation,turn_id,project_id,request_id,trace_id,run_id,run_item_id,
                 priority,idempotency_key,input_hash,input_payload,user_message_id,reference_id)
                VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,NULL,%s)
                RETURNING *""",
                (
                    command.task_id,
                    command.session_id,
                    command.operation,
                    command.turn_id,
                    command.project_id,
                    command.request_id,
                    command.trace_id,
                    command.run_id,
                    command.run_item_id,
                    command.priority,
                    effective_key,
                    content_hash,
                    json.dumps(input_payload, ensure_ascii=False),
                    approval_id,
                ),
            )
            row = cur.fetchone()
            self._event(
                cur,
                row,
                "approval.resolved",
                {
                    "approval_id": approval_id,
                    "tool_key": approval.tool_key,
                    "decision": approval.status.value,
                },
            )
            self._event(
                cur,
                row,
                "approval.continuation_queued",
                {
                    "approval_id": approval_id,
                    "tool_key": approval.tool_key,
                    "decision": approval.status.value,
                    "queue": self._settings.orchestration.agent_task_stream,
                },
            )
            cur.execute(
                f"""INSERT INTO {self._settings.database.postgres_task_outbox_table}
                (event_key,stream,payload) VALUES (%s,%s,%s::jsonb)""",
                (
                    f"agent_turn:{command.task_id}",
                    self._settings.orchestration.agent_task_stream,
                    command.model_dump_json(),
                ),
            )
        return AgentTaskRecord.model_validate(row)

    def _get_sync(self, task_id, framework_capabilities=None):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s", (task_id,))
            row = cur.fetchone()
            if row is None:
                raise KeyError(task_id)
        if framework_capabilities is not None and row["runtime_binding"] is not None:
            row = {**row, "runtime_binding": framework_capabilities.require_binding_format(row["runtime_binding"])}
        return self._record(row)

    @staticmethod
    def _idempotency_key(operation: str, value: str) -> str:
        normalized = value.strip()
        return normalized if operation == "message" else f"{operation}:{normalized}"

    @staticmethod
    def _v2_input_hash(payload, binding, model_budget=None):
        identity = {"payload": payload, "runtime_binding_fingerprint": binding.fingerprint}
        if model_budget is not None:
            identity["model_budget"] = model_budget.model_dump(mode="json")
        return PostgresAgentTaskStore._input_hash("message_v2", identity)

    @staticmethod
    def _resume_input_hash(payload, *, reference_id, binding=None, parent_task_id=None):
        if binding is None:
            return PostgresAgentTaskStore._input_hash("manual_resume", payload, reference_id=reference_id)
        return PostgresAgentTaskStore._input_hash("manual_resume_v2",
            {"runtime_binding_fingerprint": binding.fingerprint, "payload": payload},
            reference_id=f"{parent_task_id}:{reference_id}")

    @staticmethod
    def _input_hash(operation: str, payload: dict, *, reference_id: str | None = None) -> str:
        hash_payload = payload if operation == "message" else {
            "operation": operation,
            "reference_id": reference_id,
            "payload": payload,
        }
        canonical_payload = json.dumps(
            hash_payload,
            sort_keys=True,
            ensure_ascii=False,
        ).encode()
        return hashlib.sha256(canonical_payload).hexdigest()

    def _find_idempotent(self, cur, session_id, idempotency_key, content_hash, *, message_intent=False):
        cur.execute(
            f"SELECT * FROM {self._tasks} WHERE session_id=%s AND idempotency_key=%s",
            (session_id, idempotency_key),
        )
        existing = cur.fetchone()
        if existing:
            # API messages key the caller's intent, not a newly sampled model
            # configuration/time/Turn. Direct v2 and all other operations keep
            # their original exact digest comparison. No proof is rewritten.
            original_hash = (self._input_hash("message", existing["input_payload"])
                if message_intent and existing["runtime_binding"] is not None else existing["input_hash"])
            if original_hash != content_hash:
                raise AgentSubmissionConflict("Submission ID already belongs to different input")
        return existing

    def _latest_snapshot(self, cur, session_id):
        cur.execute(
            f"SELECT * FROM {self._settings.database.postgres_snapshot_table} "
            "WHERE session_id=%s ORDER BY version DESC LIMIT 1",
            (session_id,),
        )
        return cur.fetchone()

    @staticmethod
    def _assert_resume_checkpoint(session, snapshot, *, reference_id, turn_id):
        if snapshot is None:
            raise AgentSubmissionConflict("No snapshot is available for resume")
        if ((snapshot.get("graph_state") or {}).get("context_bundle") or {}).get("runtime_binding") is not None:
            raise AgentSubmissionConflict("Framework-bound checkpoint requires a v2 continuation")
        if snapshot["id"] != reference_id:
            raise AgentSubmissionConflict("Resume checkpoint changed before submission")
        if snapshot["stage"] == "waiting_approval":
            raise AgentSubmissionConflict(
                "Pending approval must be resolved through the approval API"
            )
        if snapshot["stage"] not in {"interrupted", "paused", "resumable"}:
            raise AgentSubmissionConflict("Latest snapshot is not resumable")
        snapshot_turn_id = str((snapshot.get("graph_state") or {}).get("turn_id") or f"resume_{snapshot['id']}")
        if snapshot_turn_id != turn_id:
            raise AgentSubmissionConflict("Resume turn identity no longer matches its checkpoint")
        if snapshot["stage"] == "interrupted" and not (session.get("metadata") or {}).get("pending_turn"):
            raise AgentSubmissionConflict(
                "The interrupted runtime has no durable checkpoint and cannot be resumed"
            )

    def _assert_framework_pause_resume_claim(self, cur, session, row, binding, owner):
        """Fence a v2 resume claim to the exact paused origin and native checkpoint."""
        from src.runtime.framework_message_stages import (
            FrameworkMessageStageRecoveryRequired,
            message_stage_table,
            validate_message_stage,
            pause_resume_origin_input,
            pause_resume_origin_task_id,
        )
        from src.schemas.framework_graph_input import (
            FRAMEWORK_PAUSE_VERSION,
            FRAMEWORK_PAUSE_VERSION_KEY,
            FRAMEWORK_APPROVAL_PAUSE_VERSION, FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY,
            FrameworkNativePause,
            FrameworkPreparedGraphInputAsset,
        )
        from src.schemas.session import ResumeSessionRequest

        binding_json = binding.model_dump(mode="json")
        try:
            task_input = FrameworkManualResumeTaskInput.model_validate(row["input_payload"])
            request = task_input.request
            intent = task_input.continuation
            expected_hash = self._resume_input_hash(request.model_dump(mode="json"),
                reference_id=row["reference_id"], binding=binding, parent_task_id=row["parent_task_id"])
            if expected_hash != row["input_hash"]:
                raise ValueError("resume input digest changed")
            cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s AND session_id=%s FOR UPDATE",
                (row["parent_task_id"], row["session_id"]))
            predecessor = cur.fetchone()
            if (predecessor is None or predecessor["operation"] not in PAUSE_PREDECESSORS
                or predecessor["status"] != "paused" or predecessor["turn_id"] != binding.turn_id
                or predecessor["runtime_binding"] != binding_json
                or owner["task_id"] != predecessor["id"]
                or owner["attempt_id"] != predecessor["attempt_id"]
                or owner["execution_state"] != "paused"
                or row["operation"] != "manual_resume" or row["parent_task_id"] != predecessor["id"]
                or row["reference_id"] is None or row["trace_id"] != predecessor["trace_id"]
                or row["project_id"] != predecessor["project_id"]):
                raise ValueError("paused predecessor or owner changed")
            cur.execute(f"SELECT record FROM {message_stage_table(self._settings)} WHERE binding_id=%s FOR SHARE",
                (binding.binding_id,))
            stage_row = cur.fetchone()
            if stage_row is None:
                raise ValueError("original message stage is missing")
            stage = validate_message_stage(stage_row["record"])
            origin_task_id = stage.task_id
            if predecessor["operation"] == "manual_resume":
                previous_input = FrameworkManualResumeTaskInput.model_validate(predecessor["input_payload"])
                if (previous_input.continuation.predecessor_task_id != predecessor["parent_task_id"]
                    or previous_input.continuation.origin_task_id != origin_task_id
                    or previous_input.continuation.projection_identity.binding != binding
                    or previous_input.continuation.projection_identity.snapshot_id != row["reference_id"]):
                    raise ValueError("previous pause resume lineage changed")
            cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s AND session_id=%s FOR SHARE",
                (origin_task_id, row["session_id"]))
            origin = cur.fetchone()
            if (origin is None or origin["operation"] != "message"
                or origin["turn_id"] != binding.turn_id or origin["runtime_binding"] != binding_json
                or origin["trace_id"] != (stage.execution_request or {}).get("trace_id")
                or origin["project_id"] != predecessor["project_id"]
                or stage.input_sha256 != origin["input_hash"] or stage.user_message_id != origin["user_message_id"]):
                raise ValueError("original paused message task changed")
            source_id = (stage.pause_resumes[0].predecessor_task_id if stage.pause_resumes else
                predecessor["id"] if predecessor["operation"] in APPROVAL_EXECUTIONS else stage.current_task_id)
            invocation_predecessor_id = source_id
            source_id = pause_resume_origin_task_id(stage, source_id)
            if source_id != invocation_predecessor_id:
                cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s AND session_id=%s FOR SHARE",
                    (invocation_predecessor_id, row["session_id"]))
                application_predecessor = cur.fetchone()
                if application_predecessor is None or application_predecessor["status"] != "paused":
                    raise ValueError("pause application predecessor changed")
                require_successor_lineage(cur, self._settings, application_predecessor)
                if source_id not in stage.paused_invocations:
                    from src.runtime.framework_application_projection import require_paused_application_commit

                    require_paused_application_commit(cur, self._settings, session, binding, stage)
            cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s AND session_id=%s FOR SHARE",
                (source_id, row["session_id"]))
            source = cur.fetchone()
            if (source is None or source["status"] not in (
                    {"paused", "recovery_required"} if source_id != invocation_predecessor_id else {"paused"})
                or source["operation"] not in {"message", "message_recover"} | APPROVAL_EXECUTIONS
                or source["runtime_binding"] != binding_json or source["turn_id"] != binding.turn_id
                or source["trace_id"] != predecessor["trace_id"] or source["project_id"] != predecessor["project_id"]):
                raise ValueError("original pause invocation task changed")
            prepared = pause_resume_origin_input(stage, predecessor_task_id=source_id)
            if source["operation"] in APPROVAL_EXECUTIONS:
                from src.runtime.framework_runtime_results import _approval_preparation

                if source["operation"] == "approval_recover":
                    require_successor_lineage(cur, self._settings, source)
                preparation = _approval_preparation(stage, source)
                if preparation is None or preparation.graph_input_asset != prepared:
                    raise ValueError("original pause approval preparation changed")
            snapshot = self._latest_snapshot(cur, row["session_id"])
            if (snapshot is None or snapshot["id"] != row["reference_id"] or snapshot["stage"] != "paused"
                or intent.origin_task_id != origin_task_id
                or intent.predecessor_task_id != predecessor["id"] or intent.snapshot_id != snapshot["id"]
                or intent.snapshot_version != snapshot["version"] or intent.projection_identity.binding != binding):
                raise ValueError("paused snapshot changed")
            snapshot_state = snapshot.get("graph_state") or {}
            pending = snapshot_state.get("pending_turn") or {}
            pause = FrameworkNativePause.model_validate(pending.get("native_pause"))
            from src.runtime.framework_message_recovery import require_paused_message_lineage

            require_paused_message_lineage(cur, self, stage, predecessor, binding, pause)
            pause_wire = pause.model_dump(mode="json")
            session_pending = (session.get("metadata") or {}).get("pending_turn") or {}
            if not pause.matches_subagent_topology(prepared, stage.schema_version):
                raise ValueError("Subagent pause has no frozen stage61 preparation")
            if pause.schema_version == 2 and (stage.schema_version < 39
                or prepared.feature_flags.get("framework_approval_checkpoint_pause_version") != 1):
                raise ValueError("Approval checkpoint pause has no frozen stage39 preparation")
            if (session["status"] != "paused" or session["lease_active"]
                or row["runtime_binding"] != binding_json
                or stage.task_id != origin_task_id
                or stage.binding_id != binding.binding_id or stage.phase != "runtime_submitted"
                or "runtime_result_asset" in (stage.source_manifest or {})
                or not isinstance(prepared, FrameworkPreparedGraphInputAsset)
                or prepared.session_id != binding.session_id or prepared.turn_id != binding.turn_id
                or prepared.runtime_preparation.identity.binding != binding
                or prepared.feature_flags.get(FRAMEWORK_PAUSE_VERSION_KEY) != FRAMEWORK_PAUSE_VERSION
                or (source["operation"] in APPROVAL_EXECUTIONS
                    and prepared.feature_flags.get(FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY) != FRAMEWORK_APPROVAL_PAUSE_VERSION)
                or prepared.runtime_preparation.initial_state.get("context_bundle", {}).get(FRAMEWORK_PAUSE_VERSION_KEY)
                    != FRAMEWORK_PAUSE_VERSION
                or snapshot_state.get("turn_id") != binding.turn_id
                or snapshot_state.get("context_bundle", {}).get("runtime_binding") != binding_json
                or pending.get("turn_id") != binding.turn_id or pending.get("native_pause") != pause_wire
                or (snapshot_state.get("model_response_summary") or {}).get("native_pause") != pause_wire
                or session_pending.get("turn_id") != binding.turn_id
                or (session_pending.get("context_bundle") or {}).get("runtime_binding") != binding_json
                or session_pending.get("native_pause") != pause_wire):
                raise ValueError("paused checkpoint differs from its original binding or graph input")
        except (KeyError, TypeError, ValueError, ValidationError, FrameworkMessageStageRecoveryRequired) as exc:
            raise AgentSubmissionConflict(
                "Framework pause resume requires reconciliation before claim: " + str(exc)
            ) from exc

    def _read_interrupt_sync(self, task_id):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT interrupt_requested FROM {self._tasks} WHERE id=%s", (task_id,))
            row = cur.fetchone()
            if row is None:
                raise KeyError(task_id)
            return row["interrupt_requested"]

    def _read_pause_sync(self, task_id):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT pause_requested,pause_reason FROM {self._tasks} WHERE id=%s", (task_id,))
            row = cur.fetchone()
            if row is None:
                raise KeyError(task_id)
            return bool(row["pause_requested"]), str(row["pause_reason"] or "")

    def _pause_sync(self, session_id, reason="", source="user"):
        reason = str(reason or "").strip()
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            session = self._lock_session(cur, session_id)
            cur.execute(f"""SELECT * FROM {self._tasks} WHERE session_id=%s AND status='running'
                ORDER BY sequence DESC LIMIT 1""", (session_id,))
            row = cur.fetchone()
            if row is None:
                return False
            if row["operation"] not in {"message", "manual_resume", "approval_resume"}:
                raise AgentSubmissionConflict(
                    "Cooperative pause is supported only for interactive message or resume tasks"
                )
            binding = None
            if row.get("runtime_binding") is not None:
                from src.runtime.framework_task_control import FrameworkTaskControl

                binding = FrameworkTaskControl(self).require_pause_in_transaction(cur, session, row)
            cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s FOR UPDATE", (row["id"],))
            row = cur.fetchone()
            pending_input_queue = (session.get("metadata") or {}).get("pending_input_queue") or []
            cur.execute(f"SELECT id FROM {self._tasks} WHERE session_id=%s AND id<>%s "
                        "AND status IN ('queued','waiting_resource','claimed','running') LIMIT 1",
                (session_id, row["id"]))
            if pending_input_queue or cur.fetchone() is not None:
                raise AgentSubmissionConflict(
                    "Cannot pause while session inputs are queued; let the queue settle first"
                )
            if row["pause_requested"]:
                return True
            cur.execute(f"UPDATE {self._tasks} SET pause_requested=TRUE,pause_reason=%s,updated_at=NOW() "
                        "WHERE id=%s RETURNING *", (reason, row["id"]))
            row = cur.fetchone()
            control = {
                "control_state": "pause_requested",
                "is_interrupted": False,
                "is_resumable": False,
                "last_pause_reason": reason,
                "last_control_source": source,
            }
            audit = {"source": source, "reason": reason, "task_id": row["id"]}
            if binding is not None:
                audit.update(binding_id=binding.binding_id, owner_revoked=False)
                if row["operation"] == "message":
                    from src.runtime.framework_message_recovery import pause_source_transition

                    audit["runtime_source_transition"] = pause_source_transition(cur, self, session, row, control)
            self._event(cur, row, "runtime.pause_requested", audit)
            cur.execute(f"""UPDATE {self._session_table} SET metadata=jsonb_set(
                    COALESCE(metadata,'{{}}'::jsonb),'{{control}}',
                    COALESCE(metadata->'control','{{}}'::jsonb) || %s::jsonb,true),
                    state_revision=state_revision+1,updated_at=NOW() WHERE id=%s""",
                (json.dumps(control, ensure_ascii=False), session["id"]))
            logger.info("agent_pause_request_persisted", extra={"session_id": session_id,
                "task_id": row["id"], "binding_id": binding.binding_id if binding is not None else None,
                "owner_revoked": False, "source": source})
            return True

    def _interrupt_sync(self, session_id, reason="User requested task interruption", source="user"):
        from src.runtime.framework_task_control import FrameworkTaskControl

        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            session = self._lock_session(cur, session_id)
            if FrameworkTaskControl(self).interrupt_in_transaction(cur, session, reason=reason, source=source):
                return True
            cur.execute(f"""SELECT * FROM {self._tasks} WHERE session_id=%s
                AND status IN ('queued','waiting_resource','claimed','running')
                ORDER BY sequence LIMIT 1 FOR UPDATE""", (session_id,))
            row = cur.fetchone()
            if row is None:
                return False
            if row["status"] in {"queued", "waiting_resource"}:
                self._update_status(cur, row, "cancelled", None, "user_cancelled_before_execution")
            else:
                cur.execute(
                    f"UPDATE {self._tasks} SET interrupt_requested=TRUE,updated_at=NOW() "
                    "WHERE id=%s",
                    (row["id"],),
                )
                self._event(cur, row, "runtime.interrupt_requested", {"source": "user"})
            return True

    def _list_sync(self, session_id, pending_only, limit):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            condition = "AND status IN ('queued','waiting_resource','claimed','running')" if pending_only else ""
            cur.execute(
                f"SELECT * FROM {self._tasks} WHERE session_id=%s {condition} "
                "ORDER BY sequence DESC LIMIT %s",
                (session_id, min(max(1, limit), 1000)),
            )
            return [self._record(row) for row in cur.fetchall()]

    def _list_children_sync(self, parent_task_id):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(
                f"SELECT * FROM {self._tasks} WHERE parent_task_id=%s ORDER BY sequence",
                (parent_task_id,),
            )
            return [self._record(row) for row in cur.fetchall()]

    def _list_settled_children_needing_resume_sync(self, limit):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(
                f"""SELECT child.* FROM {self._tasks} AS child
                JOIN {self._tasks} AS parent ON parent.id = child.parent_task_id
                JOIN {self._session_table} AS session ON session.id = parent.session_id
                WHERE child.operation = 'coordinator_child'
                  AND child.status IN ('completed', 'paused', 'failed', 'cancelled', 'interrupted')
                  AND child.result_payload IS NOT NULL
                  AND child.updated_at < NOW() - INTERVAL '1 second'
                  AND (session.session_mode = 'coordinator'
                       OR session.selected_agent = 'coordinator')
                  AND session.status NOT IN ('running', 'waiting_approval')
                  AND NOT (
                      COALESCE((session.metadata->'worker_failure_guard'->>'blocked')::boolean, FALSE)
                      AND COALESCE(session.metadata->'worker_failure_guard'->>'turn_id', '') = parent.turn_id
                  )
                  AND COALESCE(child.result_payload->>'status', '') <> 'waiting_approval'
                  AND NOT EXISTS (
                      SELECT 1 FROM {self._tasks} AS resume
                      WHERE resume.session_id = parent.session_id
                        AND resume.idempotency_key =
                            'coordinator_resume:' || child.id || ':' ||
                            COALESCE(child.result_payload->>'attempt_id', child.attempt_id, 'na')
                  )
                ORDER BY child.updated_at, child.sequence
                LIMIT %s""",
                (max(1, min(int(limit), 50)),),
            )
            return [self._record(row) for row in cur.fetchall()]

    def _set_result_payload_sync(self, task_id, attempt_id, fencing_token, payload):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            cur.execute(
                f"UPDATE {self._tasks} SET result_payload=%s::jsonb,updated_at=NOW() "
                "WHERE id=%s AND attempt_id=%s AND (%s::bigint IS NULL OR fencing_token=%s)",
                (
                    json.dumps(payload, ensure_ascii=False),
                    task_id,
                    attempt_id,
                    fencing_token,
                    fencing_token,
                ),
            )
            return cur.rowcount > 0

    def _cancel_unstarted_children_sync(self, parent_task_id):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            # Keep the session -> task lock order used by claim/transition and
            # by message delivery-status projection below.
            cur.execute(
                f"""SELECT session.id FROM {self._session_table} AS session
                WHERE EXISTS (
                    SELECT 1 FROM {self._tasks} AS task
                    WHERE task.session_id=session.id AND task.parent_task_id=%s
                      AND task.status IN ('queued','waiting_resource')
                      AND task.interrupt_requested=FALSE
                )
                ORDER BY session.id FOR UPDATE OF session""",
                (parent_task_id,),
            )
            cur.execute(
                f"SELECT * FROM {self._tasks} WHERE parent_task_id=%s "
                "AND status IN ('queued','waiting_resource') AND interrupt_requested=FALSE "
                "ORDER BY sequence FOR UPDATE",
                (parent_task_id,),
            )
            rows = cur.fetchall()
            for row in rows:
                self._update_status(cur, row, "cancelled", None, "parent_cancelled")
            return len(rows)

    def _reap_expired_children_sync(self, now, timeout_seconds):
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            expired_condition = """
                task.operation='coordinator_child'
                AND task.status IN ('claimed','running')
                AND task.updated_at < %s - make_interval(secs=>%s)
                AND NOT COALESCE(
                    session.metadata->>'turn_lease_token'=task.lease_token
                    AND (session.metadata->>'turn_lease_expires_at')::timestamptz
                        >= %s - make_interval(secs=>%s), FALSE)
            """
            cutoff_params = (now, timeout_seconds, now, timeout_seconds)
            # Claim/finish lock session before task. Take the same locks here,
            # so renewals cannot race the timeout decision or deadlock finish.
            cur.execute(
                f"""SELECT session.id FROM {self._session_table} AS session
                WHERE EXISTS (SELECT 1 FROM {self._tasks} AS task
                    WHERE task.session_id=session.id AND {expired_condition})
                ORDER BY session.id FOR UPDATE OF session SKIP LOCKED LIMIT 50""",
                cutoff_params,
            )
            sessions = cur.fetchall()
            rows = []
            for session in sessions:
                cur.execute(
                    f"""SELECT task.* FROM {self._tasks} AS task
                    JOIN {self._session_table} AS session ON session.id=task.session_id
                    WHERE session.id=%s AND {expired_condition}
                    ORDER BY task.sequence FOR UPDATE OF task SKIP LOCKED LIMIT %s""",
                    (session["id"], *cutoff_params, 50 - len(rows)),
                )
                rows.extend(cur.fetchall())
                if len(rows) == 50:
                    break
            reaped = []
            for row in rows:
                self._end_attempt(cur, row, "failed", "coordinator_child_timeout")
                self._interrupt_expired_session(cur, row)
                cur.execute(
                    f"""UPDATE {self._tasks} SET status='failed', result_status=NULL,
                    waiting_reason=NULL, error_code='coordinator_child_timeout',
                    result_payload=jsonb_set(jsonb_set(
                        COALESCE(result_payload,'{{}}'::jsonb),
                        '{{status}}',%s::jsonb),'{{summary}}',%s::jsonb),
                    updated_at=NOW() WHERE id=%s""",
                    (
                        json.dumps("failed", ensure_ascii=False),
                        json.dumps("coordinator child timeout", ensure_ascii=False),
                        row["id"],
                    ),
                )
                if row.get("user_message_id"):
                    cur.execute(
                        f"""UPDATE {self._settings.database.postgres_message_table}
                        SET metadata=metadata || jsonb_build_object('delivery_status',%s::text)
                        WHERE id=%s""",
                        ("failed", row["user_message_id"]),
                    )
                    if cur.rowcount > 0:
                        cur.execute(
                            f"UPDATE {self._session_table} "
                            "SET state_revision=state_revision+1 WHERE id=%s",
                            (row["session_id"],),
                        )
                self._event(
                    cur,
                    row,
                    "agent_task.failed",
                    {"status": "failed", "reason": "coordinator_child_timeout"},
                )
                reaped.append({
                    "id": row["id"],
                    "parent_task_id": row["parent_task_id"],
                    "session_id": row["session_id"],
                    "turn_id": row["turn_id"],
                })
            return reaped

    def _lock_session(self, cur, session_id):
        cur.execute(f"SELECT * FROM {self._session_table} WHERE id=%s FOR UPDATE", (session_id,))
        session = cur.fetchone()
        if session is None:
            raise KeyError(session_id)
        cur.execute("SELECT COALESCE(%s::timestamptz > clock_timestamp(), FALSE) AS lease_active",
            ((session["metadata"] or {}).get("turn_lease_expires_at"),))
        lease_active = cur.fetchone()["lease_active"]
        # Match PostgresSessionStore's public identity conversion: PostgreSQL
        # returns UUID objects, while AgentTaskCommand carries string IDs.
        session = {**session, "lease_active": lease_active,
            "project_id": str(session["project_id"]) if session["project_id"] is not None else None}
        logger.debug("agent_session_identity_loaded", extra={"session_id": session_id,
            "project_id": session["project_id"]})
        return session

    def _renew_framework_execution_sync(self, task, lease_seconds):
        if task.runtime_owner is None:
            raise ValueError("Framework heartbeat requires a captured execution owner")
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            configure_runtime_owner_transaction(cur, self._settings)
            if task.runtime_owner.controlled_case_lease is not None:
                # The original atomic wait/settlement closes execution before
                # its Python waiter receives the receipt. Serialize with that
                # transition on Session, then classify this physical attempt
                # before entering the live-write fence. False grants no ACK:
                # the Dispatcher still validates its original scoped receipt.
                cur.execute(f"SELECT id FROM {self._session_table} WHERE id=%s FOR UPDATE", (task.session_id,))
                cur.fetchone()
                cur.execute(f"SELECT status FROM {self._tasks} WHERE id=%s AND session_id=%s "
                    "AND attempt_id=%s AND attempt_no=%s AND worker_id=%s AND lease_token=%s "
                    "AND runtime_binding=%s::jsonb", (task.id, task.session_id, task.attempt_id,
                        task.attempt_no, task.worker_id, task.lease_token,
                        json.dumps(task.runtime_binding.model_dump(mode="json"))))
                physical = cur.fetchone()
                if physical is not None and physical["status"] == "completed":
                    logger.info("framework_execution_renewal_closed", extra={"task_id": task.id,
                        "attempt_id": task.attempt_id, "binding_id": task.runtime_binding.binding_id,
                        "task_status": physical["status"], "automatic_replay": False})
                    return False
            try:
                case = assert_runtime_owner(cur, self._settings, task.runtime_owner,
                    states=("claimed", "running") if task.runtime_owner.controlled_case_lease is not None else ("running",))
            except ContinuationLeaseLostError:
                return False
            cur.execute(f"""UPDATE {self._session_table} SET metadata=metadata || jsonb_build_object(
                'turn_lease_expires_at', to_jsonb(clock_timestamp() + %s * INTERVAL '1 second'))
                WHERE id=%s RETURNING (metadata->>'turn_lease_expires_at')::timestamptz AS expires_at""",
                (lease_seconds, task.session_id))
            expires_at = cur.fetchone()["expires_at"]
            cur.execute(f"UPDATE {runtime_owner_table(self._settings)} SET expires_at=%s WHERE binding_id=%s",
                (expires_at, task.runtime_binding.binding_id))
            if case is not None:
                case.store._write_item(cur, case.item.model_copy(update={"lease_expires_at": expires_at,
                    "updated_at": expires_at - timedelta(seconds=lease_seconds)}))
        if case is not None:
            logger.info("controlled_case_execution_renewed", extra={"task_id": task.id,
                "attempt_id": task.attempt_id, "execution_id": case.attempt.id,
                "run_id": case.lease.run_id, "run_item_id": case.item.id})
        return True

    def _claim_sync(self, task_id, worker_id, expected_binding=None, framework_capabilities=None, check_model_ledger=False,
                    case_command=None):
        if framework_capabilities is not None and expected_binding is None:
            raise ValueError("Framework compatibility requires a framework binding")
        if check_model_ledger and framework_capabilities is None:
            raise ValueError("Model ledger compatibility requires framework capabilities")
        if (expected_binding is not None and expected_binding.release_reference is not None
            and framework_capabilities is None):
            logger.warning("framework_release_reader_unavailable", extra={
                "task_id": task_id, "binding_id": expected_binding.binding_id,
                "worker_id": worker_id, "reason": "framework_release_artifact_unavailable"})
            raise TaskDeferred("framework_release_artifact_unavailable")
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            if expected_binding is not None:
                configure_runtime_owner_transaction(cur, self._settings)
            cur.execute(f"SELECT session_id FROM {self._tasks} WHERE id=%s", (task_id,))
            identity = cur.fetchone()
            if identity is None:
                raise KeyError(task_id)
            session = self._lock_session(cur, identity["session_id"])
            case = None
            if case_command is not None:
                from src.runtime.controlled_case_execution import prepare_case_claim

                case = prepare_case_claim(cur, self, case_command, framework_capabilities)
            binding_reader = (framework_capabilities.require_binding_format
                if framework_capabilities is not None else RuntimeBinding.model_validate)
            try:
                if expected_binding is not None:
                    binding_owner = lock_owner_row(cur, self._settings, expected_binding, binding_reader=binding_reader)
                cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s FOR UPDATE", (task_id,))
                row = cur.fetchone()
                saved_binding = binding_reader(row["runtime_binding"]) if row.get("runtime_binding") is not None else None
            except TaskDeferred as exc:
                logger.warning("framework_binding_reader_unavailable", extra={
                    "task_id": task_id, "binding_id": expected_binding.binding_id,
                    "worker_id": worker_id, "reason": str(exc)})
                raise
            if saved_binding != expected_binding:
                raise ValueError("Agent claim runtime binding does not match the durable task")
            if row["operation"] == "case_execute" and case is None:
                raise ValueError("Controlled case claim requires its reference and original RunItem lease")
            if row["operation"] == "case_settle":
                raise ValueError("Controlled case settlement requires its scoped settlement claim")
            if row["operation"] == "case_approval":
                raise ValueError("Controlled case approval requires its dedicated dual-owner continuation claim")
            if framework_capabilities is not None:
                try:
                    framework_capabilities.require_release(saved_binding)
                except TaskDeferred as exc:
                    logger.warning("framework_release_reader_unavailable", extra={
                        "task_id": task_id, "binding_id": saved_binding.binding_id,
                        "worker_id": worker_id, "reason": str(exc)})
                    raise
                from src.runtime.framework_message_stages import FrameworkMessageStages

                try:
                    compatible_stage = FrameworkMessageStages(self).require_worker_compatibility(
                        cur, saved_binding, framework_capabilities)
                except TaskDeferred as exc:
                    logger.warning("framework_message_stage_reader_unavailable", extra={
                        "task_id": task_id, "binding_id": saved_binding.binding_id,
                        "worker_id": worker_id, "reason": str(exc)})
                    raise
                if (row["operation"] == "message" and row["status"] in {"queued", "waiting_resource", "claimed"}
                    and (compatible_stage is None or compatible_stage.phase in {"submitted", "orchestrating", "orchestrated"})):
                    try:
                        framework_capabilities.require_transcript_format(
                            SimpleNamespace(id=session["id"], metadata=session["metadata"]), saved_binding)
                    except TaskDeferred as exc:
                        logger.warning("framework_transcript_reader_unavailable", extra={
                            "task_id": task_id, "binding_id": saved_binding.binding_id,
                            "worker_id": worker_id, "reason": str(exc)})
                        raise
                from src.runtime.framework_approval_journal import FrameworkApprovalJournal

                try:
                    FrameworkApprovalJournal(self._settings).require_worker_compatibility(
                        cur, saved_binding, framework_capabilities)
                except TaskDeferred as exc:
                    logger.warning("framework_approval_reader_unavailable", extra={
                        "task_id": task_id, "binding_id": saved_binding.binding_id,
                        "worker_id": worker_id, "reason": str(exc)})
                    raise
                if row["operation"] == "approval_recover" and "recovery_proof" in (row["input_payload"] or {}):
                    try:
                        framework_capabilities.require_recovery_proof_format(row["input_payload"]["recovery_proof"])
                    except TaskDeferred as exc:
                        logger.warning("framework_recovery_proof_reader_unavailable", extra={
                            "task_id": task_id, "binding_id": saved_binding.binding_id,
                            "worker_id": worker_id, "reason": str(exc)})
                        raise
            if check_model_ledger:
                from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

                try:
                    PostgresFrameworkModelCalls(self._settings).require_worker_compatibility(
                        cur, saved_binding, framework_capabilities,
                        require_budget=(row["status"] not in TERMINAL_AGENT_TASK_STATUSES
                            and row["operation"] != "framework_reconcile"))
                except TaskDeferred as exc:
                    logger.warning("framework_model_reader_unavailable", extra={
                        "task_id": task_id, "binding_id": saved_binding.binding_id,
                        "worker_id": worker_id, "reason": str(exc)})
                    raise
            if row["status"] in TERMINAL_AGENT_TASK_STATUSES:
                return self._record(row)
            paused_expiry = False
            paused_settlement_commit = None
            from src.runtime.framework_approval_settlement import (
                require_paused_expiry_observation, require_paused_settlement_entry, is_paused_settlement_work,
            )

            # Declared scope routes queued work only. The existing claim ports
            # below authenticate originals/issuance before creating an attempt.
            routed_pause_work = (saved_binding is not None and row["status"] in {"queued", "waiting_resource"}
                and is_paused_settlement_work(row))
            scoped_pause_expiry = (saved_binding is not None and session["status"] == "running"
                and row["status"] == "running" and not session["lease_active"]
                and is_paused_settlement_work(row))
            if (session["status"] == "paused" and row.get("operation") != "manual_resume" and not routed_pause_work) or scoped_pause_expiry:
                from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
                from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

                try:
                    if row["operation"] == "framework_reconcile" or is_paused_settlement_work(row):
                        paused_settlement_commit = require_paused_settlement_entry(cur, self, session, saved_binding,
                            row, binding_owner if saved_binding is not None else None)
                    else:
                        paused_expiry = require_paused_expiry_observation(cur, self._settings, session, row,
                            saved_binding, binding_owner if saved_binding is not None else None)
                except (FrameworkApprovalRecoveryRequired, FrameworkMessageStageRecoveryRequired, ValidationError) as exc:
                    logger.warning("framework_paused_expiry_observation_rejected", extra={"task_id": task_id,
                        "binding_id": saved_binding.binding_id, "error_type": type(exc).__name__})
                    raise TaskDeferred("framework_paused_expiry_requires_reconciliation") from exc
                if not (paused_expiry or paused_settlement_commit):
                    raise TaskDeferred("Session is paused; resume its checkpoint before claiming new work")
            pending = (session["metadata"] or {}).get("pending_turn") or {}
            pending_binding = (pending.get("context_bundle") or {}).get("runtime_binding")
            control = (session["metadata"] or {}).get("control") or {}
            if (row["operation"] in {"message", "message_recover"} and pending_binding is not None
                and pending.get("turn_id") != row["turn_id"]
                and control.get("last_interrupt_binding_id") != pending_binding.get("binding_id")):
                raise TaskDeferred("Pending framework Turn must settle before a later message")
            if row["operation"] == "message":
                cur.execute(f"SELECT id FROM {self._tasks} WHERE session_id=%s AND operation='message_recover' "
                    "AND turn_id<>%s AND status IN ('queued','waiting_resource','claimed','running') LIMIT 1",
                    (row["session_id"], row["turn_id"]))
                if cur.fetchone() is not None:
                    raise TaskDeferred("Pending message recovery must settle before a later message")
            if row["status"] in {"claimed", "running"}:
                if session["lease_active"] and session["metadata"].get("turn_lease_token") == row["lease_token"]:
                    raise TaskDeferred("Agent task is owned by another worker")
                # A running model/tool may already have changed external state.
                # Never replay it merely because Redis redelivered its command.
                if row["status"] == "running":
                    self._update_status(cur, row, "recovery_required", None, "execution_owner_expired")
                    if paused_expiry or paused_settlement_commit:
                        if paused_settlement_commit is not None:
                            self._confirm_application_settlement(cur, row, paused_settlement_commit, status="paused")
                        self._clear_lease(cur, row)
                        logger.info("framework_paused_execution_expiry_observed", extra={"task_id": task_id,
                            "binding_id": saved_binding.binding_id, "owner_epoch": binding_owner["owner_epoch"]})
                    else:
                        self._interrupt_expired_session(cur, row)
                    # Return the persisted transition, including its database
                    # timestamp, as other status-transition branches do.
                    cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s", (task_id,))
                    return self._record(cur.fetchone())
                self._end_attempt(cur, row, "interrupted", "owner_expired_before_execution")
                if saved_binding is not None:
                    self._event(cur, row, "agent_task.interrupted", {
                        "status": "interrupted", "reason": "owner_expired_before_execution"})
            if row.get("operation") == "manual_resume":
                if saved_binding is not None:
                    try:
                        self._assert_framework_pause_resume_claim(cur, session, row, saved_binding, binding_owner)
                    except AgentSubmissionConflict as exc:
                        self._update_status(cur, row, "recovery_required", None, "framework_pause_resume_changed")
                        logger.warning("framework_pause_resume_claim_rejected", extra={
                            "task_id": task_id, "binding_id": saved_binding.binding_id,
                            "predecessor_task_id": row.get("parent_task_id"),
                            "recovery_reason": str(exc) or "paused_checkpoint_or_owner_changed",
                            "error_type": type(exc).__name__,
                            "error_detail": str(exc),
                        })
                        cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s", (task_id,))
                        return self._record(cur.fetchone())
                else:
                    try:
                        self._assert_resume_checkpoint(
                            session,
                            self._latest_snapshot(cur, row["session_id"]),
                            reference_id=row.get("reference_id"),
                            turn_id=row["turn_id"],
                        )
                    except AgentSubmissionConflict:
                        self._update_status(cur, row, "failed", None, "resume_checkpoint_changed")
                        cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s", (task_id,))
                        return self._record(cur.fetchone())
            framework_approval = saved_binding is not None and row.get("operation") in {"approval_resume", "approval_recover"}
            framework_reconciliation = saved_binding is not None and row.get("operation") == "framework_reconcile"
            framework_message_recovery = saved_binding is not None and row.get("operation") == "message_recover"
            if framework_message_recovery:
                from src.runtime.framework_message_recovery import require_message_recovery_claim
                from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

                try:
                    require_message_recovery_claim(cur, self, session, saved_binding, row, binding_owner)
                except (FrameworkMessageStageRecoveryRequired, ValidationError) as exc:
                    self._update_status(cur, row, "recovery_required", None, "framework_message_recovery_changed")
                    logger.warning("framework_message_recovery_claim_rejected", extra={"task_id": task_id,
                        "binding_id": saved_binding.binding_id, "error_type": type(exc).__name__})
                    cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s", (task_id,))
                    return self._record(cur.fetchone())
            if framework_reconciliation:
                from src.runtime.framework_approval_recovery import require_reconciliation_claim
                from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired

                try:
                    require_reconciliation_claim(cur, self, session, saved_binding, row, binding_owner)
                except (FrameworkApprovalRecoveryRequired, ValidationError) as exc:
                    self._update_status(cur, row, "recovery_required", None, "framework_reconciliation_changed")
                    logger.warning("framework_reconciliation_claim_rejected", extra={"task_id": task_id,
                        "binding_id": saved_binding.binding_id, "error_type": type(exc).__name__})
                    cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s", (task_id,))
                    return self._record(cur.fetchone())
            if framework_approval:
                from src.runtime.framework_approval_submission import assert_claimable_approval
                from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
                from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

                if row["operation"] == "approval_resume":
                    cur.execute(f"SELECT id FROM {self._tasks} WHERE session_id=%s AND turn_id=%s "
                        "AND operation IN ('framework_reconcile','approval_recover') "
                        "AND status IN ('queued','waiting_resource','claimed','running') LIMIT 1",
                        (row["session_id"], row["turn_id"]))
                    if cur.fetchone() is not None:
                        raise TaskDeferred("Framework recovery must finish before sibling continuations")
                if (binding_owner["execution_state"] in {"failed", "recovery_required"}
                    and not row["interrupt_requested"]):
                    raise TaskDeferred("Framework Turn requires reconciliation before approval continuation")
                try:
                    assert_claimable_approval(cur, self, session, saved_binding, row, binding_owner)
                except (AgentSubmissionConflict, FrameworkApprovalRecoveryRequired, FrameworkMessageStageRecoveryRequired, ValidationError) as exc:
                    obsolete = isinstance(exc, AgentSubmissionConflict)
                    status = "cancelled" if obsolete else "recovery_required"
                    self._update_status(cur, row, status, None, "approval_continuation_changed")
                    logger.warning("framework_approval_claim_rejected", extra={"task_id": task_id,
                        "binding_id": saved_binding.binding_id, "status": status, "error_type": type(exc).__name__})
                    cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s", (task_id,))
                    return self._record(cur.fetchone())
            if session["lease_active"] or (
                session["status"] == "waiting_approval"
                and row.get("operation") != "approval_resume"
                and not (framework_approval or framework_reconciliation)
            ):
                raise TaskDeferred("Session is occupied or waiting for approval")
            if session["status"] == "running" and session["metadata"].get("turn_lease_token") != row["lease_token"]:
                raise TaskDeferred("Session has other active work")
            cur.execute(
                f"""SELECT id FROM {self._tasks} WHERE session_id=%s AND sequence<%s
                AND status IN ('queued','waiting_resource','claimed','running')
                AND NOT (%s AND operation='message' AND turn_id<>%s
                    AND status IN ('queued','waiting_resource'))
                AND NOT (%s AND operation IN ('approval_resume','approval_recover') AND turn_id=%s
                    AND status IN ('queued','waiting_resource'))
                LIMIT 1""",
                (row["session_id"], row["sequence"], framework_approval or framework_reconciliation or framework_message_recovery,
                    row["turn_id"], framework_reconciliation or row["operation"] == "approval_recover", row["turn_id"]),
            )
            if cur.fetchone():
                raise TaskDeferred("An earlier session input is pending")
            if case is not None:
                from src.runtime.controlled_case_execution import require_case_submission

                cur.execute("SELECT clock_timestamp() AS now")
                require_case_submission(cur, self, row, case, cur.fetchone()["now"])
            row = self._claim_task_attempt(cur, row, worker_id)
            if saved_binding is not None:
                row = self._adopt_runtime_owner(cur, row, saved_binding, worker_id,
                    case_lease=case.lease if case is not None else None)
                if row["operation"] == "approval_recover":
                    from src.runtime.framework_approval_finalization import is_finalization_task, adopt_finalization_owner
                    from src.runtime.framework_approval_settlement import is_settlement_task, adopt_settlement_owner

                    if is_finalization_task(row):
                        adopt_finalization_owner(cur, self._settings, row, row["runtime_owner"])
                    elif is_settlement_task(row):
                        adopt_settlement_owner(cur, self._settings, row, row["runtime_owner"])
            self._event(cur, row, "agent_task.claimed", ({
                "binding_id": saved_binding.binding_id,
                "owner_epoch": row["runtime_owner"].owner_epoch,
            } if saved_binding is not None else {}))
        return self._record(row)

    def _adopt_runtime_owner(self, cur, row, binding, worker_id, *, case_lease=None):
        """Adopt a verified physical claim; keep reservation and execution distinct."""
        cur.execute(f"""UPDATE {runtime_owner_table(self._settings)} SET
            owner_epoch=owner_epoch+1,owner_token=%s,task_id=%s,attempt_id=%s,worker_id=%s,
            expires_at=(SELECT (metadata->>'turn_lease_expires_at')::timestamptz
                FROM {self._session_table} WHERE id=%s),execution_state='claimed'
            WHERE binding_id=%s RETURNING owner_epoch""",
            (row["lease_token"], row["id"], row["attempt_id"], worker_id, row["session_id"], binding.binding_id))
        return {**row, "runtime_owner": RuntimeExecutionOwner(binding=binding,
            owner_epoch=cur.fetchone()["owner_epoch"], owner_token=row["lease_token"], task_id=row["id"],
            attempt_id=row["attempt_id"], worker_id=worker_id, controlled_case_lease=case_lease)}

    def _claim_task_attempt(self, cur, row, worker_id):
        """Existing task/Session lease kernel, not graph execution authority.

        Caller holds the Session/task locks and has verified its own scoped
        admission. Runtime owner adoption remains only in the graph claimant.
        """
        token, attempt_id = uuid4().hex, str(uuid4())
        cur.execute(f"""UPDATE {self._tasks} SET status='claimed', attempt_no=attempt_no+1,
            attempt_id=%s, lease_token=%s, worker_id=%s, waiting_reason=NULL, updated_at=NOW()
            WHERE id=%s RETURNING *""", (attempt_id, token, worker_id, row["id"]))
        row = cur.fetchone()
        cur.execute(f"""INSERT INTO {self._attempts}
            (id,task_id,attempt_no,worker_id,lease_token,status)
            VALUES (%s,%s,%s,%s,%s,'claimed')""",
            (attempt_id, row["id"], row["attempt_no"], worker_id, token))
        cur.execute(f"""UPDATE {self._session_table} SET metadata=metadata || jsonb_build_object(
            'turn_lease_turn_id',%s::text,'turn_lease_owner',%s::text,'turn_lease_token',%s::text,
            'turn_lease_expires_at',to_jsonb(clock_timestamp() + %s * INTERVAL '1 second')),
            state_revision=state_revision+1, updated_at=NOW() WHERE id=%s""",
            (row["turn_id"], worker_id, token, self._settings.orchestration.turn_execution_lease_seconds, row["session_id"]))
        return row

    def _transition_sync(
        self,
        task,
        status,
        result_status,
        reason,
        resource_id,
        fencing_token,
        *, case_approval_preparer=None,
    ):
        settlement = None
        settlement_event = None
        case_input = None
        with postgres_connect(self._settings) as conn, conn.cursor() as cur:
            if task.runtime_binding is not None:
                configure_runtime_owner_transaction(cur, self._settings)
            session = self._lock_session(cur, task.session_id)
            case = None
            if task.runtime_binding is not None:
                if task.runtime_owner is None:
                    raise ContinuationLeaseLostError("Framework task requires its captured execution owner")
                case = assert_runtime_owner(cur, self._settings, task.runtime_owner, states=("claimed", "running"))
            cur.execute(f"SELECT * FROM {self._tasks} WHERE id=%s FOR UPDATE", (task.id,))
            row = cur.fetchone()
            if not row or row["attempt_id"] != task.attempt_id or row["lease_token"] != task.lease_token:
                raise ContinuationLeaseLostError("Agent task attempt is no longer owned")
            self._sessions._assert_turn_lease_sync(cur, task.session_id, task.lease_token)
            if row["status"] not in {"claimed", "running"}:
                raise ContinuationLeaseLostError("Agent task attempt is already settled")
            if status in {"running", "waiting_resource"} and row["status"] != "claimed":
                raise ValueError("Only a claimed task can start or wait for admission")
            if row["operation"] == "case_execute" and status == "running":
                from src.runtime.controlled_case_execution import prepare_case_start

                case_input = prepare_case_start(cur, self, row, case, task)
            if row["operation"] == "case_approval" and status == "running":
                from src.runtime.framework_tool_materials import OriginalToolInputs

                if case_approval_preparer is None:
                    raise ValueError("Controlled approval start requires its dedicated admission transaction")
                case_input = case_approval_preparer(cur, row, case, task)
                if isinstance(case_input, OriginalToolInputs):
                    # No transition or event may precede the unlocked object read.
                    return case_input
            if row["operation"] == "case_approval" and status == "waiting_resource":
                raise ValueError("Controlled approval deferral requires its dedicated admission transaction")
            if row["operation"] in {"case_execute", "case_approval"} and status == "completed":
                logger.warning("controlled_case_finalizer_required", extra={"task_id": task.id,
                    "attempt_id": task.attempt_id, "binding_id": task.runtime_binding.binding_id,
                    "recovery_reason": "controlled_case_application_projection_unavailable"})
                raise ValueError("Controlled case completion requires its unique application finalizer")
            if (task.runtime_binding is not None and row["operation"] in APPROVAL_EXECUTIONS
                and status in {"paused", "completed"}):
                from src.runtime.framework_approval_finalization import _stage as approval_stage, _require
                from src.runtime.framework_approval_finalization import is_paused_finalization_task
                from src.runtime.framework_approval_settlement import (
                    require_original_paused_approval_settlement, require_projected_approval_settlement, is_paused_settlement_task,
                )

                pause_stage = approval_stage(cur, self._settings, task.runtime_binding)
                if pause_stage is not None and "paused_runtime_result_asset" in (pause_stage.source_manifest or {}):
                    _require(status == result_status == "paused",
                        "Original paused result requires paused status and result")
                    if is_paused_settlement_task(row) or is_paused_finalization_task(row):
                        settlement = require_projected_approval_settlement(cur, self._settings, session,
                            row, task.runtime_owner, pause_stage)
                        self._confirm_application_settlement(cur, row, settlement, status="paused")
                    else:
                        settlement = require_original_paused_approval_settlement(cur, self._settings, session,
                            row, task.runtime_owner, pause_stage)
                    settlement_event = "framework_approval_paused_settled"
            if (task.runtime_binding is not None and row["operation"] in {"message", "message_recover", "approval_resume", "approval_recover"}
                and status == "completed"):
                from src.runtime.framework_message_recovery import _stage, require_projected_settlement
                from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

                approval_settlement = row["operation"] in {"approval_resume", "approval_recover"}
                if approval_settlement:
                    from src.runtime.framework_approval_finalization import _stage as approval_stage
                    from src.runtime.framework_approval_settlement import require_projected_approval_settlement

                    stage = approval_stage(cur, self._settings, task.runtime_binding)
                else:
                    stage = _stage(cur, self, task.runtime_binding)
                if stage is not None and stage.phase == "projected":
                    if result_status != "completed":
                        raise FrameworkMessageStageRecoveryRequired("Projected settlement requires a completed result")
                    settlement = (require_projected_approval_settlement(cur, self._settings, session, row, task.runtime_owner, stage)
                        if approval_settlement else require_projected_settlement(cur, self, session, row, task.runtime_owner, stage))
                    self._confirm_application_settlement(cur, row, settlement)
                    settlement_event = ("framework_approval_projected_settled" if approval_settlement
                        else "framework_message_projected_settled")
            if (task.runtime_binding is not None and row["operation"] == "manual_resume"
                and status == "completed"):
                from src.runtime.framework_message_recovery import _stage, require_projected_pause_resume_settlement
                from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

                stage = _stage(cur, self, task.runtime_binding)
                if stage is not None and stage.phase == "projected":
                    if result_status != "completed":
                        raise FrameworkMessageStageRecoveryRequired(
                            "Projected pause resume settlement requires a completed result"
                        )
                    settlement = require_projected_pause_resume_settlement(cur, self, session, row,
                        task.runtime_owner, stage)
                    self._confirm_application_settlement(cur, row, settlement)
                    settlement_event = "framework_pause_resume_projected_settled"
                elif (stage is None or stage.phase != "runtime_submitted"
                    or result_status != "waiting_approval"):
                    raise FrameworkMessageStageRecoveryRequired(
                        "Unprojected pause resume may settle only as waiting_approval"
                    )
            if status == "running":
                if not resource_id or fencing_token is None:
                    raise ValueError("Running Agent task requires resource fencing metadata")
                cur.execute(
                    f"UPDATE {self._tasks} SET resource_id=%s,fencing_token=%s WHERE id=%s RETURNING *",
                    (resource_id, fencing_token, row["id"]),
                )
                row = cur.fetchone()
            # Only explicit Worker finish observes local execution settlement.
            # Control/reaper writes use _update_status's false default; neither
            # fact proves that a separately sent model/tool operation stopped.
            self._update_status(cur, row, status, result_status, reason,
                execution_returned=status in TERMINAL_AGENT_TASK_STATUSES)
            if status == "running":
                cur.execute(
                    f"UPDATE {self._session_table} SET status='running', "
                    "state_revision=state_revision+1, updated_at=NOW() WHERE id=%s",
                    (task.session_id,),
                )
            else:
                if status in {"failed", "cancelled", "recovery_required"}:
                    self._interrupt_expired_session(cur, row)
                self._clear_lease(cur, row)
            if row["operation"] == "case_approval" and status == "running":
                # All event/Session writes may have waited. Recheck both leases
                # only after their paired running transition, on a fresh DB clock.
                assert_runtime_owner(cur, self._settings, task.runtime_owner)
                from src.runtime.controlled_case_execution import require_case_deadline

                require_case_deadline(cur, self._settings, task.runtime_binding)

        if settlement is not None:
            logger.info(settlement_event or "framework_projected_result_settled", extra={"task_id": task.id,
                "attempt_id": task.attempt_id, "binding_id": task.runtime_binding.binding_id,
                "origin_commit_task_id": settlement.task_id,
                "result_reference": settlement.output_message_id or settlement.snapshot_id})
        return case_input

    def _confirm_application_settlement(self, cur, row, settlement, *, status="completed"):
        """Restore the already verified application state, not its finalizer.

        Caller holds the Session lock and has checked its scoped settlement
        proof and current lease after all potentially blocking source reads.
        """
        cur.execute(f"UPDATE {self._session_table} SET status=%s, "
            "metadata=jsonb_set(metadata,'{control}',COALESCE(metadata->'control','{}'::jsonb) || %s::jsonb), "
            "state_revision=state_revision+1,updated_at=clock_timestamp() WHERE id=%s",
            (status, json.dumps(settlement.control), row["session_id"]))

    def _update_status(self, cur, row, status, result_status, reason, *, execution_returned=False):
        if row.get("runtime_binding") is not None:
            saved_binding = RuntimeBinding.model_validate(row["runtime_binding"])
            cur.execute(f"""UPDATE {runtime_owner_table(self._settings)} SET execution_state=%s,
                expires_at=CASE WHEN %s='running' THEN expires_at ELSE clock_timestamp() END
                WHERE binding_id=%s AND owner_token=%s""",
                (status, status, saved_binding.binding_id, row["lease_token"]))
        self._update_task_status(cur, row, status, result_status, reason, execution_returned=execution_returned)

    def _update_task_status(self, cur, row, status, result_status, reason, *, execution_returned=False):
        """Task/attempt/event kernel; does not change graph execution authority."""
        cur.execute(f"""UPDATE {self._tasks} SET status=%s, result_status=%s,
            waiting_reason=%s, error_code=%s, updated_at=NOW() WHERE id=%s""",
            (status, result_status, reason if status == "waiting_resource" else None,
             reason if status != "waiting_resource" else None, row["id"]))
        self._end_attempt(cur, row, status, reason)
        if status in TERMINAL_AGENT_TASK_STATUSES and row.get("user_message_id"):
            cur.execute(f"""UPDATE {self._settings.database.postgres_message_table}
                SET metadata=metadata || jsonb_build_object('delivery_status',%s::text) WHERE id=%s""",
                (status, row["user_message_id"]))
            if cur.rowcount > 0:
                cur.execute(
                    f"UPDATE {self._session_table} "
                    "SET state_revision=state_revision+1 WHERE id=%s",
                    (row["session_id"],),
                )
        self._event(
            cur,
            row,
            f"agent_task.{status}",
            {
                "status": status,
                "result_status": result_status,
                "reason": reason,
                **({"execution_returned": execution_returned} if row.get("runtime_binding") is not None else {}),
            },
        )

    def _end_attempt(self, cur, row, status, reason):
        if row["attempt_id"]:
            cur.execute(
                f"UPDATE {self._attempts} SET status=%s,error_code=%s,"
                "finished_at=CASE WHEN %s='running' THEN NULL ELSE NOW() END "
                "WHERE id=%s",
                (status, reason, status, row["attempt_id"]),
            )

    def _interrupt_expired_session(self, cur, row):
        cur.execute(f"""UPDATE {self._session_table} SET status='interrupted', metadata=jsonb_set(metadata,
            '{{control}}', COALESCE(metadata->'control','{{}}'::jsonb) ||
            '{{"control_state":"interrupted","is_interrupted":true,"preserve_resources":true}}'::jsonb),
            state_revision=state_revision+1, updated_at=NOW()
            WHERE id=%s AND (metadata->>'turn_lease_token'=%s OR NOT(metadata ? 'turn_lease_token'))""",
            (row["session_id"], row["lease_token"]))
        self._clear_lease(cur, row)

    def _clear_lease(self, cur, row):
        cur.execute(f"""UPDATE {self._session_table} SET metadata=metadata - 'turn_lease_turn_id' -
            'turn_lease_owner' - 'turn_lease_token' - 'turn_lease_expires_at',
            state_revision=state_revision+1, updated_at=NOW()
            WHERE id=%s AND metadata->>'turn_lease_token'=%s""", (row["session_id"], row["lease_token"]))

    def _event(self, cur, row, event_type, payload):
        observed_at = datetime.now(timezone.utc)
        if row.get("runtime_binding") is not None and row.get("attempt_id") and event_type.startswith("agent_task."):
            from src.runtime.framework_worker_activity import ACTIVITY_KEY, capture_worker_activity

            cur.execute("SELECT clock_timestamp() AS observed_at")
            observed_at = cur.fetchone()["observed_at"]
            payload = {**payload, ACTIVITY_KEY: capture_worker_activity(row,
                status=event_type.removeprefix("agent_task."), result_status=payload.get("result_status"),
                execution_returned=payload.get("execution_returned", False), observed_at=observed_at)}
        self._sessions.append_event_in_transaction(cur, row["session_id"], ExecutionEvent(
            type=event_type, session_id=row["session_id"], timestamp=observed_at,
            request_id=row["request_id"], trace_id=row["trace_id"], turn_id=row["turn_id"],
            run_id=row.get("run_id"), run_item_id=row.get("run_item_id"),
            attempt_id=row.get("attempt_id"), worker_id=row.get("worker_id"),
            resource_id=row.get("resource_id"),
            payload={"task_id": row["id"], "turn_id": row["turn_id"], **payload},
        ))

    @staticmethod
    def _record(row):
        return AgentTaskExecution.model_validate({**row, "input": row["input_payload"]})
