"""Read-only evidence for an external resource cleanup operation."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, TypeAdapter, field_validator, model_validator, model_serializer
from src.schemas.browser_cleanup_query import BrowserCleanupTargetQueryRequest,BrowserResourceQueryObservation,BrowserProcessIdentity
from src.schemas.browser_cleanup_completion import BrowserCleanupCompletionObservation


class ResourceCleanupClaim(BaseModel):
    """One existing external operation, possibly reached by another delivery."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    status: Literal["started", "in_progress", "terminal"]
    delivery_task_id: str = Field(min_length=1)
    receipt_task_id: str = Field(min_length=1)

    @model_validator(mode="after")
    def require_started_identity(self):
        if self.status=="started" and self.receipt_task_id!=self.delivery_task_id:
            raise ValueError("A cleanup alias cannot authorize a new external dispatch")
        return self


class ResourceCleanupTargetQueryRequest(BaseModel):
    """Version 2 binds a failed original; version 1 keeps its exact old shape."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    schema_version: Literal[1, 2]
    scope: Literal["resource_cleanup_target_query_only"]
    method: Literal["docker_ps_all_full_id"]
    lease: dict[str, Any]
    lease_namespace: str = Field(min_length=1)
    observer_worker_id: str = Field(min_length=1)
    failure_receipt_sha256: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")

    @field_validator("schema_version", mode="before")
    @classmethod
    def explicit_version(cls, value):
        if type(value) is not int:
            raise ValueError("Cleanup query requires an explicit integer version")
        return value

    @model_validator(mode="after")
    def require_scope(self):
        if ((self.schema_version == 2) != (self.failure_receipt_sha256 is not None)
                or "lease_token" in self.lease):
            raise ValueError("Cleanup query scope differs from its original evidence")
        return self

    @model_serializer(mode="wrap")
    def preserve_original_format(self, handler):
        data = handler(self)
        if self.schema_version == 1:
            data.pop("failure_receipt_sha256", None)
        return data


class DockerResourceAbsenceObservation(BaseModel):
    """A target query, not proof of command success or reversed side effects."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[1] = 1
    scope: Literal["docker_container_absence_only"] = "docker_container_absence_only"
    method: Literal["docker_ps_all_full_id"] = "docker_ps_all_full_id"
    container_id: str = Field(min_length=64, max_length=64, pattern=r"^[a-f0-9]{64}$")
    allocation_id: str = Field(min_length=32, max_length=32, pattern=r"^[a-f0-9]{32}$")
    lease_namespace: str = Field(min_length=1)
    observer_worker_id: str = Field(min_length=1)
    observed_at: datetime

    @field_validator("observed_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Docker absence observation requires a timezone")
        return value


class DockerResourceQueryObservation(BaseModel):
    """A bounded target-query result; presence/unknown never grant execution."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[1] = 1
    scope: Literal["docker_cleanup_target_query_only"] = "docker_cleanup_target_query_only"
    status: Literal["absent", "present", "unknown"]
    reason_code: Literal["container_absent", "container_present", "query_failed", "query_unconfirmed",
        "identity_unavailable", "allocation_identity_mismatch"]
    observed_at: datetime
    error_type: str | None = Field(default=None, min_length=1)
    absence_observation: DockerResourceAbsenceObservation | None = None

    @field_validator("observed_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        return DockerResourceAbsenceObservation.require_timezone(value)

    @model_validator(mode="after")
    def require_coherent_result(self):
        expected = {"container_absent": "absent", "container_present": "present"}.get(self.reason_code, "unknown")
        if self.status != expected:
            raise ValueError("Docker query status differs from its reason")
        if (self.status == "absent") != (self.absence_observation is not None):
            raise ValueError("Only a confirmed absence query carries absence evidence")
        if self.absence_observation is not None and self.absence_observation.observed_at != self.observed_at:
            raise ValueError("Docker query and absence evidence have different observation times")
        if (self.reason_code == "query_failed") != (self.error_type is not None):
            raise ValueError("Only a failed Docker query carries an error type")
        return self

    @property
    def cleanup_completion_observation(self):
        return self.absence_observation


cleanup_query_request_adapter=TypeAdapter(Annotated[ResourceCleanupTargetQueryRequest|BrowserCleanupTargetQueryRequest,
    Field(discriminator="method")])
cleanup_query_result_adapter=TypeAdapter(Annotated[DockerResourceQueryObservation|BrowserResourceQueryObservation,
    Field(discriminator="scope")])


class ResourceCleanupReconciliation(BaseModel):
    """A cleanup receipt view that never grants another execution attempt."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[1,2] = 1
    scope: Literal["resource_cleanup_reconciliation_only"] = "resource_cleanup_reconciliation_only"
    task_id: str = Field(min_length=1)
    receipt_task_id: str | None = Field(default=None, min_length=1)
    resource_id: str = Field(min_length=1)
    resource_type: str = Field(min_length=1)
    external_resource_id: str | None = None
    allocation_id: str | None = None
    browser_process_pid: int | None = Field(default=None,ge=1,strict=True)
    browser_process_created_at: float | None = None
    status: Literal["completed", "unknown", "drifted", "observed_absent"]
    receipt_status: Literal["running", "completed", "skipped", "failed"] | None = None
    terminal_status: Literal["completed", "skipped"] | None = None
    attempts: StrictInt = Field(ge=0)
    worker_id: str | None = None
    error_type: str | None = None
    completed_at: datetime | None = None
    target_query_id: str | None = Field(default=None, min_length=1)
    target_observed_at: datetime | None = None
    target_absence_scope: Literal["docker_container_absence_only",
        "browser_native_scope_closed_process_set_absent"] | None = None
    reason_code: Literal[
        "receipt_missing",
        "receipt_running",
        "receipt_failed",
        "receipt_completed",
        "receipt_skipped",
        "receipt_identity_drift",
        "receipt_status_invalid",
        "failed_receipt_target_absent",
        "receipt_operation_ambiguous",
    ]

    @model_validator(mode="after")
    def require_target_scope(self):
        targeted=self.browser_process_pid is not None or self.browser_process_created_at is not None
        if (self.schema_version==2)!=targeted:
            raise ValueError("Cleanup reconciliation version differs from its process scope")
        if targeted:
            BrowserProcessIdentity(pid=self.browser_process_pid,created_at=self.browser_process_created_at)
            if self.resource_type!="browser" or not self.allocation_id or self.external_resource_id!=self.allocation_id:
                raise ValueError("Cleanup process reconciliation requires its browser allocation")
        proof=(self.target_query_id,self.target_observed_at,self.target_absence_scope)
        if self.status=="observed_absent":
            if (any(value is None for value in proof) or self.receipt_task_id is None
                or self.receipt_status!="failed" or self.terminal_status is not None
                or self.reason_code!="failed_receipt_target_absent"):
                raise ValueError("Observed target absence has no coherent independent proof")
            DockerResourceAbsenceObservation.require_timezone(self.target_observed_at)
        elif any(value is not None for value in proof) or self.reason_code=="failed_receipt_target_absent":
            raise ValueError("Cleanup target proof differs from its observation scope")
        return self

    @model_serializer(mode="wrap")
    def preserve_original_format(self,handler):
        data=handler(self)
        if self.schema_version==1:
            data.pop("browser_process_pid",None)
            data.pop("browser_process_created_at",None)
        return data
