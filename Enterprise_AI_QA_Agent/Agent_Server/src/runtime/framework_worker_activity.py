"""Worker facts piggyback on existing transactional Agent task events.

No upstream counterpart (checked: Agent task state transitions and ordered
Session events, Codex rmcp-client active_time_timeout, v4 section 6.3): the
reference timer is process-local. Persist nested waits in the same event journal
under the owner fence; do not add a timer/scheduler or infer stops from lease
expiry. Missing history stays missing.
"""
from __future__ import annotations

import logging

from src.schemas.framework_worker_activity import (
    FrameworkWorkerActivity, WorkerActivityBoundary, WorkerActivityEvent,
    WorkerActivityWaitBoundary, WorkerActivityWaitEvent,
)
from src.schemas.runtime_binding import RuntimeBinding


ACTIVITY_KEY = "framework_worker_activity"
WAIT_ACTIVITY_KEY = "framework_worker_activity_wait"
WAIT_EVENT_TYPES = {
    "started": "agent_task.activity_wait_started",
    "finished": "agent_task.activity_wait_finished",
}
logger = logging.getLogger(__name__)


def _identity(task, attempt):
    binding = RuntimeBinding.model_validate(task["runtime_binding"])
    if binding.session_id != task["session_id"] or binding.turn_id != task["turn_id"]:
        raise ValueError("Worker activity differs from its durable task binding")
    return dict(binding_id=binding.binding_id, session_id=task["session_id"],
        turn_id=task["turn_id"], task_id=task["id"], attempt_id=attempt["id"], worker_id=attempt["worker_id"])


def capture_worker_activity(task, *, status, result_status, execution_returned, observed_at):
    return WorkerActivityBoundary(**_identity(task, {"id": task["attempt_id"], "worker_id": task["worker_id"]}),
        event=WorkerActivityEvent(status=status, result_status=result_status,
            execution_returned=execution_returned, observed_at=observed_at)).model_dump(mode="json")


def capture_worker_activity_wait(task, *, wait_id, transition, owner_epoch, observed_at):
    return WorkerActivityWaitBoundary(
        **_identity(task, {"id": task["attempt_id"], "worker_id": task["worker_id"]}),
        event=WorkerActivityWaitEvent(
            wait_id=wait_id, transition=transition, owner_epoch=owner_epoch, observed_at=observed_at,
        ),
    ).model_dump(mode="json")


def read_worker_activity(task, attempts, events):
    """Validate raw facts against task/attempt/event identities, without writes.

    Missing old events yield None, not fabricated zero activity. A visible
    prefix cannot establish complete coverage, even if its claim was observed.
    """
    journals = {attempt["id"]: None for attempt in attempts}
    task_binding_id = RuntimeBinding.model_validate(task["runtime_binding"]).binding_id
    identities = {attempt["id"]: _identity(task, attempt) for attempt in attempts}
    points = {attempt["id"]: [] for attempt in attempts}
    boundaries = {attempt["id"]: [] for attempt in attempts}
    waits = {attempt["id"]: [] for attempt in attempts}
    wait_boundaries = []
    wait_diagnostics = []
    claim_epochs = {}
    for row in events:
        payload = row.get("payload") or {}
        context = payload.get("_harness_context") or {}
        if row["type"] == "agent_task.claimed":
            owner_epoch = payload.get("owner_epoch")
            claim_attempt_id = context.get("attempt_id")
            claim_worker_id = context.get("worker_id")
            claim_identity_matches = (
                row["session_id"] == task["session_id"]
                and payload.get("task_id") == task["id"]
                and payload.get("turn_id") == task["turn_id"]
                and payload.get("binding_id") == task_binding_id
                and identities.get(claim_attempt_id, {}).get("worker_id") == claim_worker_id
            )
            if (claim_identity_matches and type(owner_epoch) is int and owner_epoch >= 1
                and claim_attempt_id and claim_worker_id):
                claim_epochs.setdefault((claim_attempt_id, claim_worker_id), set()).add(owner_epoch)
        wait_raw = payload.get(WAIT_ACTIVITY_KEY)
        if wait_raw is not None:
            try:
                boundary = WorkerActivityWaitBoundary.model_validate(wait_raw)
            except ValueError as exc:
                logger.warning("framework_worker_activity_wait_original_rejected", extra={
                    "task_id": task["id"], "event_id": row.get("id"),
                    "event_sequence": row.get("event_sequence"), "error_type": type(exc).__name__,
                    "automatic_replay": False,
                })
                raise
            identity = boundary.model_dump(exclude={"event", "schema_version", "scope"})
            point = boundary.event
            if (identities.get(boundary.attempt_id) != identity
                or row["session_id"] != boundary.session_id
                or payload.get("task_id") != boundary.task_id
                or payload.get("turn_id") != boundary.turn_id
                or row["type"] != WAIT_EVENT_TYPES[point.transition]
                or row["timestamp"] != point.observed_at
                or payload.get("owner_epoch") != point.owner_epoch
                or context.get("attempt_id") != boundary.attempt_id
                or context.get("worker_id") != boundary.worker_id):
                logger.warning("framework_worker_activity_wait_original_rejected", extra={
                    "binding_id": identities.get(boundary.attempt_id, {}).get("binding_id"),
                    "task_id": task["id"], "event_id": row.get("id"),
                    "event_sequence": row.get("event_sequence"), "wait_id": point.wait_id,
                    "transition": point.transition, "owner_epoch": point.owner_epoch,
                    "reason": "durable_identity_mismatch", "automatic_replay": False,
                })
                raise ValueError("Worker activity wait differs from its durable event or owner identity")
            waits[boundary.attempt_id].append(point)
            wait_boundaries.append(boundary)
            wait_diagnostics.append(dict(attempt_id=boundary.attempt_id, event_id=row.get("id"),
                event_sequence=row.get("event_sequence"),
                wait_id=point.wait_id, transition=point.transition, owner_epoch=point.owner_epoch,
                observed_at=point.observed_at.isoformat()))
            continue
        raw = payload.get(ACTIVITY_KEY)
        if raw is None:
            continue
        boundary = WorkerActivityBoundary.model_validate(raw)
        identity = boundary.model_dump(exclude={"event", "schema_version", "scope"})
        point = boundary.event
        if (identities.get(boundary.attempt_id) != identity
            or row["session_id"] != boundary.session_id
            or payload.get("task_id") != boundary.task_id
            or payload.get("turn_id") != boundary.turn_id
            or row["type"] != f"agent_task.{point.status}"
            or row["timestamp"] != point.observed_at
            or payload.get("result_status") != point.result_status
            or payload.get("execution_returned", False) != point.execution_returned
            or payload.get("status", point.status) != point.status
            or context.get("attempt_id") != boundary.attempt_id):
            raise ValueError("Worker activity differs from its durable event or attempt identity")
        points[boundary.attempt_id].append(point)
        boundaries[boundary.attempt_id].append(dict(event_id=row["id"], event_sequence=row["event_sequence"],
            status=point.status, observed_at=point.observed_at.isoformat(), execution_returned=point.execution_returned))
    for boundary in wait_boundaries:
        if boundary.event.owner_epoch not in claim_epochs.get((boundary.attempt_id, boundary.worker_id), set()):
            logger.warning("framework_worker_activity_wait_original_rejected", extra={
                "binding_id": identities.get(boundary.attempt_id, {}).get("binding_id"),
                "task_id": task["id"], "attempt_id": boundary.attempt_id,
                "wait_id": boundary.event.wait_id, "transition": boundary.event.transition,
                "owner_epoch": boundary.event.owner_epoch, "reason": "owner_claim_missing",
                "automatic_replay": False,
            })
            raise ValueError("Worker activity wait has no matching durable owner claim")
    for attempt in attempts:
        observed = points[attempt["id"]]
        if attempt["id"] == task["attempt_id"] and attempt["status"] != task["status"]:
            raise ValueError("Worker activity task and current attempt states disagree")
        if observed or waits[attempt["id"]]:
            if not observed:
                logger.warning("framework_worker_activity_wait_original_rejected", extra={
                    "binding_id": identities[attempt["id"]]["binding_id"], "task_id": task["id"],
                    "attempt_id": attempt["id"], "activity_wait_count": len(waits[attempt["id"]]),
                    "reason": "worker_activity_journal_missing", "automatic_replay": False,
                })
                raise ValueError("Worker activity wait has no matching Worker activity journal")
            try:
                journal = FrameworkWorkerActivity(**identities[attempt["id"]], events=observed,
                    waits=waits[attempt["id"]])
            except ValueError as exc:
                logger.warning("framework_worker_activity_originals_rejected", extra={
                    "binding_id": identities[attempt["id"]]["binding_id"], "task_id": task["id"],
                    "attempt_id": attempt["id"], "activity_event_count": len(observed),
                    "activity_boundaries": boundaries[attempt["id"]], "error_type": type(exc).__name__,
                    "activity_wait_count": len(waits[attempt["id"]]),
                    "activity_wait_boundaries": [item for item in wait_diagnostics
                        if item["attempt_id"] == attempt["id"]],
                    "automatic_replay": False})
                for index, boundary in enumerate(boundaries[attempt["id"]], 1):
                    logger.warning("framework_worker_activity_original_boundary", extra={
                        "binding_id": identities[attempt["id"]]["binding_id"], "task_id": task["id"],
                        "attempt_id": attempt["id"], "activity_boundary_index": index,
                        "activity_event_id": boundary["event_id"], "activity_event_sequence": boundary["event_sequence"],
                        "activity_status": boundary["status"], "activity_observed_at": boundary["observed_at"],
                        "activity_execution_returned": boundary["execution_returned"], "automatic_replay": False})
                raise
            if journal.events[-1].status != attempt["status"]:
                raise ValueError("Worker activity differs from its durable attempt state")
            journals[attempt["id"]] = journal
    return journals
