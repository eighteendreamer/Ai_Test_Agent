"""Observed Worker task boundaries; neither precise CPU time nor external stops."""
from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.schemas.agent_task import AgentTaskStatus, TERMINAL_AGENT_TASK_STATUSES
from src.schemas.framework_model_call import union_activity_intervals


_WORKER_ACTIVITY_ALLOWED_TRANSITIONS = {
    "claimed": frozenset({"running", "waiting_resource"}) | TERMINAL_AGENT_TASK_STATUSES,
    "running": TERMINAL_AGENT_TASK_STATUSES,
}


class WorkerActivityEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: AgentTaskStatus
    result_status: str | None = None
    execution_returned: bool
    observed_at: datetime

    @model_validator(mode="after")
    def validate_boundary(self):
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("Worker activity observation must include a timezone")
        if self.execution_returned and self.status not in TERMINAL_AGENT_TASK_STATUSES:
            raise ValueError("Worker return requires a terminal task state")
        return self


class WorkerActivityIdentity(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    scope: Literal["worker_task_state_transitions"] = "worker_task_state_transitions"
    binding_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    turn_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    worker_id: str = Field(min_length=1)


class WorkerActivityWaitEvent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    wait_id: str = Field(min_length=1)
    transition: Literal["started", "finished"]
    owner_epoch: int = Field(ge=1, strict=True)
    observed_at: datetime

    @model_validator(mode="after")
    def validate_observation(self):
        if self.observed_at.tzinfo is None or self.observed_at.utcoffset() is None:
            raise ValueError("Worker activity wait observation must include a timezone")
        return self


class WorkerActivityWaitBoundary(WorkerActivityIdentity):
    event: WorkerActivityWaitEvent


class WorkerActivityBoundary(WorkerActivityIdentity):
    event: WorkerActivityEvent


class FrameworkWorkerActivity(WorkerActivityIdentity):
    events: list[WorkerActivityEvent] = Field(min_length=1)
    waits: list[WorkerActivityWaitEvent] = Field(default_factory=list)

    @property
    def origin_observed(self) -> bool:
        # Seeing claim is not proof of complete writer or nested-wait coverage.
        return self.events[0].status == "claimed"

    @model_validator(mode="after")
    def validate_event_order(self):
        for previous, current in zip(self.events, self.events[1:]):
            if current.observed_at < previous.observed_at:
                raise ValueError("Worker activity observations are out of order")
            if current.status not in _WORKER_ACTIVITY_ALLOWED_TRANSITIONS.get(previous.status, frozenset()):
                raise ValueError("Worker activity has an invalid Worker attempt transition")
        return self

    @model_validator(mode="after")
    def validate_wait_order(self):
        waits = {}
        for event in self.waits:
            transitions = waits.setdefault(event.wait_id, {})
            if event.transition in transitions:
                raise ValueError("Worker activity wait has a duplicate transition")
            if event.transition == "started":
                if "finished" in transitions:
                    raise ValueError("Worker activity wait finished before it started")
                transitions["started"] = event
                continue
            started = transitions.get("started")
            if started is None or started.owner_epoch != event.owner_epoch:
                raise ValueError("Worker activity wait completion has no matching owner start")
            if event.observed_at < started.observed_at:
                raise ValueError("Worker activity wait completion precedes its start")
            transitions["finished"] = event
        return self

    def activity_intervals(self, *, as_of: datetime | None = None) -> list[tuple[datetime, datetime]]:
        """Exclude claim/admission and complete nested waits; retain unknown tails.

        Task completion alone is not a return: control/reaper writes can settle
        a row while its Worker is still alive. A return closes only the local
        dispatch span; model/tool operations retain their independent tails.
        Only paired wait observations are subtracted. An open wait is not proof
        that its Worker stopped, so its containing activity remains charged.
        """
        intervals = []
        started_at = None
        for event in self.events:
            if event.status == "running" and started_at is None:
                started_at = event.observed_at
            if started_at is not None and event.execution_returned:
                intervals.append((started_at, event.observed_at))
                started_at = None
        if started_at is not None:
            intervals.append((started_at, None))
        complete_waits = {}
        for event in self.waits:
            if event.transition == "started":
                complete_waits[event.wait_id] = [event.observed_at, None]
            else:
                complete_waits[event.wait_id][1] = event.observed_at
        merged_waits = union_activity_intervals(
            (start, end) for start, end in complete_waits.values() if end is not None
        )
        for wait_start, wait_end in merged_waits:
            remaining = []
            contained = False
            for interval_start, interval_end in intervals:
                comparison_end = interval_end if interval_end is not None else as_of
                if comparison_end is None:
                    remaining.append((interval_start, interval_end))
                    continue
                if interval_start <= wait_start and wait_end <= comparison_end:
                    contained = True
                    if wait_start > interval_start:
                        remaining.append((interval_start, wait_start))
                    if wait_end < comparison_end:
                        remaining.append((wait_end, interval_end))
                elif wait_end <= interval_start or wait_start >= comparison_end:
                    remaining.append((interval_start, interval_end))
                else:
                    raise ValueError("Worker activity wait is outside its active interval")
            if not contained and not any(
                interval_end is None and as_of is None for _, interval_end in intervals
            ):
                raise ValueError("Worker activity wait has no containing active interval")
            intervals = remaining
        return union_activity_intervals(intervals, as_of=as_of)
