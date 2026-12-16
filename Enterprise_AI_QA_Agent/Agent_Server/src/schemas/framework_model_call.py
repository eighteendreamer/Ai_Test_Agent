"""Durable model accounting values; credentials and execution tokens stay out."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, computed_field, field_validator, model_serializer, model_validator

from src.schemas.model_config import ModelInvocationParameters, ModelTransport


class _ModelCallValue(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class FrameworkModelBudget(_ModelCallValue):
    schema_version: Literal[1, 2, 3] = 1
    max_calls: StrictInt = Field(ge=1, le=100_000)
    max_tokens: StrictInt = Field(ge=1, le=1_000_000_000_000)
    deadline_at: datetime
    model_config_fingerprints: dict[str, str] = Field(min_length=1)
    model_configurations: dict[str, ModelInvocationParameters] | None = Field(
        default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def validate_configuration_evidence(self):
        if self.schema_version == 1:
            if self.model_configurations is not None:
                raise ValueError("Model budget v1 has no configuration snapshot contract")
        elif self.model_configurations is None or self.model_configurations.keys() != self.model_config_fingerprints.keys():
            raise ValueError(f"Model budget v{self.schema_version} requires every model configuration snapshot")
        else:
            for key, snapshot in self.model_configurations.items():
                if snapshot.key != key or snapshot.fingerprint != self.model_config_fingerprints[key]:
                    raise ValueError("Model budget configuration identity or fingerprint differs from its snapshot")
        return self

    @field_validator("deadline_at")
    @classmethod
    def require_timezone(cls, value):
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Model budget deadline must include a timezone")
        return value

    @field_validator("model_config_fingerprints")
    @classmethod
    def require_model_identities(cls, value):
        if any(not key.strip() or not fingerprint.strip() for key, fingerprint in value.items()):
            raise ValueError("Model budget requires explicit model identities")
        return value

    def root_configuration(self, fingerprint: str) -> ModelInvocationParameters | None:
        """Read the binding's root identity, not a current default or role guess.

        V1 has no configuration originals and keeps its existing orchestration
        contract. This derived value does not add a field to any wire format.
        """
        if self.schema_version == 1:
            return None
        roots = [snapshot for snapshot in (self.model_configurations or {}).values()
            if snapshot.fingerprint == fingerprint]
        if len(roots) != 1:
            raise ValueError("Model budget does not identify exactly one frozen root model")
        return roots[0]

    @property
    def graph_input_reservation_version(self) -> Literal[1, 2]:
        """V3 identifies the provider-visible graph estimate; DTO rules stay unchanged."""
        return 2 if self.schema_version == 3 else 1


class FrameworkModelCallIntent(_ModelCallValue):
    position_version: Literal[1] | None = None
    attempt_id: str = Field(min_length=1, max_length=160)
    logical_call_id: str = Field(min_length=1, max_length=160)
    branch_id: str = Field(min_length=1, max_length=160)
    parent_branch_id: str | None = Field(default=None, min_length=1, max_length=160)
    checkpoint_namespace: str | None = Field(default=None, max_length=512)
    purpose: Literal["agent", "subagent", "summary"]
    model_key: str = Field(min_length=1, max_length=160)
    model_config_fingerprint: str = Field(min_length=1, max_length=128)
    transport: ModelTransport
    request_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    reserved_input_tokens: StrictInt = Field(ge=0, le=1_000_000_000_000)
    reserved_output_tokens: StrictInt = Field(ge=1, le=1_000_000_000_000)
    retry_of_attempt_id: str | None = Field(default=None, min_length=1, max_length=160)
    summary_source_message_ids: list[str] | None = None
    summary_source_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    # Direct inputs retain their exact original wire form. Older strict readers
    # must defer before claiming a call that requires a native summary event.
    summary_source_version: Literal[2] | None = Field(default=None, exclude_if=lambda value: value is None)

    @field_validator("summary_source_version", mode="before")
    @classmethod
    def require_summary_source_version(cls, value):
        if type(value) is not int:
            raise ValueError("An explicit summary source version must be an integer")
        return value

    @model_validator(mode="after")
    def validate_lineage(self):
        if self.parent_branch_id == self.branch_id:
            raise ValueError("Model branch cannot be its own parent")
        if self.purpose == "subagent" and self.parent_branch_id is None:
            raise ValueError("Subagent call requires its parent branch")
        if self.purpose == "subagent" and not self.checkpoint_namespace:
            raise ValueError("Subagent call requires its native checkpoint namespace")
        if self.retry_of_attempt_id == self.attempt_id:
            raise ValueError("Model retry must have a new attempt identity")
        if self.purpose == "summary":
            if self.summary_source_version is not None and (
                self.position_version is None or self.summary_source_message_ids is None):
                raise ValueError("Repeated summary requires a graph position and source proof")
            if ((self.summary_source_message_ids is None) != (self.summary_source_sha256 is None)
                or (self.summary_source_message_ids is not None and (
                    not self.summary_source_message_ids
                    or len(set(self.summary_source_message_ids)) != len(self.summary_source_message_ids)
                    or any(not item for item in self.summary_source_message_ids)))):
                raise ValueError("Summary model call source material must be complete or absent")
        elif (self.summary_source_message_ids is not None or self.summary_source_sha256 is not None
              or self.summary_source_version is not None):
            raise ValueError("Only summary model calls may carry source message material")
        return self

    @property
    def reserved_tokens(self) -> int:
        return self.reserved_input_tokens + self.reserved_output_tokens


class FrameworkModelUsage(_ModelCallValue):
    input_tokens: StrictInt = Field(ge=0)
    output_tokens: StrictInt = Field(ge=0)
    total_tokens: StrictInt = Field(ge=0)

    @model_validator(mode="after")
    def validate_total(self):
        if self.total_tokens < self.input_tokens + self.output_tokens:
            raise ValueError("Model total usage cannot be smaller than input plus output")
        return self


class FrameworkModelObject(_ModelCallValue):
    storage_uri: str = Field(pattern=r"^rustfs://[^/]+/.+")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: StrictInt = Field(ge=1)


class FrameworkModelResponseObservation(_ModelCallValue):
    schema_version: Literal[1] = 1
    observation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    response: FrameworkModelObject
    response_kind: Literal["langchain_messages", "model_invocation_result"]
    authoritative: Literal[False] = False
    observed_at: datetime


def response_observation_id(binding_id: str, attempt_id: str, response_kind: str, response_sha256: str) -> str:
    identity = json.dumps([binding_id, attempt_id, response_kind, response_sha256], separators=(",", ":"))
    return hashlib.sha256(identity.encode()).hexdigest()


class FrameworkModelWireObservation(_ModelCallValue):
    schema_version: Literal[1] = 1
    observation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    request: FrameworkModelObject | None = None
    response: FrameworkModelObject | None = None
    request_headers: dict[str, str] = Field(default_factory=dict)
    response_headers: dict[str, str] = Field(default_factory=dict)
    response_status_code: StrictInt | None = Field(default=None, ge=100, le=599)
    request_body_truncated: bool = False
    response_body_truncated: bool = False
    response_complete: bool = False
    attempt_sequence: StrictInt = Field(ge=1)
    authoritative: Literal[False] = False
    observed_at: datetime


def union_activity_intervals(
    intervals: Iterable[tuple[datetime, datetime | None]],
    *,
    as_of: datetime | None = None,
) -> list[tuple[datetime, datetime]]:
    """Normalize and union durable activity intervals without double-counting.

    ``None`` is an open tail.  It is intentionally rejected unless callers
    provide the observation time used for its conservative upper bound.
    """
    normalized: list[tuple[datetime, datetime]] = []
    for start, end in intervals:
        if start.tzinfo is None or start.utcoffset() is None:
            raise ValueError("Activity interval start must include a timezone")
        effective_end = end
        if effective_end is None:
            if as_of is None:
                raise ValueError("Open activity requires an explicit as_of observation time")
            effective_end = as_of
        if effective_end.tzinfo is None or effective_end.utcoffset() is None:
            raise ValueError("Activity interval end must include a timezone")
        if effective_end < start:
            raise ValueError("Activity interval ends before it starts")
        if effective_end != start:
            normalized.append((start, effective_end))

    normalized.sort(key=lambda item: (item[0], item[1]))
    merged: list[tuple[datetime, datetime]] = []
    for start, end in normalized:
        if not merged or start > merged[-1][1]:
            merged.append((start, end))
            continue
        previous_start, previous_end = merged[-1]
        if end > previous_end:
            merged[-1] = (previous_start, end)
    return merged


class FrameworkModelReservationOwner(_ModelCallValue):
    owner_epoch: StrictInt = Field(ge=1)
    owner_task_id: str = Field(min_length=1)
    owner_attempt_id: str = Field(min_length=1)
    observer_token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def model_evidence_prefix(binding_id: str, attempt_id: str, upload_id: str) -> str:
    return f"framework-models/{hashlib.sha256(binding_id.encode()).hexdigest()}/{hashlib.sha256(attempt_id.encode()).hexdigest()}/{upload_id}"


class FrameworkModelEvidenceUpload(_ModelCallValue):
    """An immutable pre-write identity, not an upload or settlement receipt."""

    schema_version: Literal[1] = 1
    binding_id: str = Field(min_length=1)
    binding_fingerprint: str = Field(min_length=1)
    upload_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    intent: FrameworkModelCallIntent
    origin: FrameworkModelReservationOwner
    stage: Literal["request", "response", "wire-request", "wire-response"]
    target: FrameworkModelObject
    created_at: datetime
    authoritative: Literal[False] = False

    @model_validator(mode="after")
    def validate_identity(self):
        extension = "bin" if self.stage.startswith("wire-") else "json"
        expected = model_evidence_prefix(self.binding_id, self.intent.attempt_id, self.upload_id)
        object_name = self.target.storage_uri.split("/", 3)[-1]
        if object_name != f"{expected}/{self.stage}.{extension}":
            raise ValueError("Upload object target differs from its original identity")
        if self.stage == "request" and self.target.sha256 != self.intent.request_sha256:
            raise ValueError("Upload request target differs from its original request identity")
        if self.created_at.tzinfo is None or self.created_at.utcoffset() is None:
            raise ValueError("Upload identity requires a timezone-aware creation time")
        return self


class FrameworkModelReservationTransfer(_ModelCallValue):
    predecessor: FrameworkModelReservationOwner
    successor: FrameworkModelReservationOwner
    predecessor_record_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    transferred_at: datetime

    @model_validator(mode="after")
    def validate_transfer(self):
        if self.successor.owner_epoch <= self.predecessor.owner_epoch:
            raise ValueError("Model reservation transfer requires a newer execution owner")
        if self.transferred_at.tzinfo is None or self.transferred_at.utcoffset() is None:
            raise ValueError("Model reservation transfer time must include a timezone")
        return self


class FrameworkModelCallRecord(_ModelCallValue):
    schema_version: Literal[1, 2, 3] = 1
    binding_id: str
    intent: FrameworkModelCallIntent
    owner_epoch: int
    owner_task_id: str
    owner_attempt_id: str
    observer_token_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    request: FrameworkModelObject | None = None
    response_observations: list[FrameworkModelResponseObservation] = Field(default_factory=list)
    wire_observations: list[FrameworkModelWireObservation] = Field(default_factory=list)
    phase: Literal["ready", "invoking", "completed", "unknown"]
    usage: FrameworkModelUsage | None = None
    outcome_code: str | None = None
    created_at: datetime
    started_at: datetime | None = None
    settled_at: datetime | None = None
    settled_response_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    reservation_transfers: list[FrameworkModelReservationTransfer] = Field(default_factory=list)

    @model_serializer(mode="wrap")
    def preserve_legacy_facts(self, handler):
        value = handler(self)
        if self.schema_version < 3 and self.settled_response_id is None:
            value.pop("settled_response_id", None)
        return value

    @model_validator(mode="after")
    def validate_response_settlement(self):
        if self.settled_response_id is None:
            return self
        matches = [item for item in self.response_observations if item.observation_id == self.settled_response_id]
        if (self.schema_version < 3 or self.phase != "completed" or self.started_at is None or self.settled_at is None
            or self.outcome_code is not None or len(matches) != 1):
            raise ValueError("Settled model response requires its completed attempt and unique observation")
        selected = matches[0]
        if selected.observed_at > self.settled_at:
            raise ValueError("Settled model response time precedes its original observation")
        if self.settled_response_id != response_observation_id(
            self.binding_id, self.intent.attempt_id, selected.response_kind, selected.response.sha256):
            raise ValueError("Settled model response identity differs from its original observation")
        return self

    @model_validator(mode="after")
    def validate_transfers(self):
        if self.schema_version == 1 and self.reservation_transfers:
            raise ValueError("Model call v1 has no reservation transfer contract")
        for previous, current in zip(self.reservation_transfers, self.reservation_transfers[1:]):
            if previous.successor != current.predecessor:
                raise ValueError("Model reservation transfer lineage is not continuous")
        if self.reservation_transfers:
            successor = self.reservation_transfers[-1].successor
            if any(getattr(self, field) != getattr(successor, field) for field in type(successor).model_fields):
                raise ValueError("Model reservation owner differs from its transfer lineage")
        return self


class FrameworkModelBudgetSnapshot(_ModelCallValue):
    policy: FrameworkModelBudget
    calls: list[FrameworkModelCallRecord]

    @computed_field
    @property
    def reserved_calls(self) -> int:
        # A prepared or unknown attempt still occupies its original call slot.
        return len(self.calls)

    @computed_field
    @property
    def charged_tokens(self) -> int:
        return sum(call.usage.total_tokens if call.usage is not None else call.intent.reserved_tokens
            for call in self.calls)

    @computed_field
    @property
    def actual_tokens(self) -> int:
        return sum(call.usage.total_tokens for call in self.calls if call.usage is not None)

    @computed_field
    @property
    def unknown_calls(self) -> int:
        return sum(call.phase == "unknown" for call in self.calls)

    @computed_field
    @property
    def unmeasured_calls(self) -> int:
        return sum(call.phase == "completed" and call.usage is None for call in self.calls)

    def root_activity_intervals(
        self,
        *,
        as_of: datetime | None = None,
    ) -> list[tuple[datetime, datetime]]:
        """Return the persisted model activity intervals after unioning overlap.

        The root ledger owns calls from the root and its child branches.  Their
        wall-clock intervals can overlap, so summing call durations would
        overstate root activity.  A still-invoking call has no durable end yet;
        callers must provide an explicit observation time to obtain its
        conservative open-tail interval instead of silently treating it as
        zero.
        """
        intervals = [
            (call.started_at, call.settled_at)
            for call in self.calls
            if call.started_at is not None
        ]
        return union_activity_intervals(intervals, as_of=as_of)

    def root_activity_seconds(self, *, as_of: datetime | None = None) -> float:
        """Return the union duration in seconds, preserving open-tail evidence."""
        return sum((end - start).total_seconds() for start, end in self.root_activity_intervals(as_of=as_of))
