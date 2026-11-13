"""Completion proof for a closed native browser scope and its original PID set."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class BrowserCleanupCompletionObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[1] = 1
    scope: Literal["browser_native_scope_closed_process_set_absent"] = "browser_native_scope_closed_process_set_absent"
    method: Literal["windows_job_wait_handles_and_accounting_zero_plus_psutil_pid_create_time"] = (
        "windows_job_wait_handles_and_accounting_zero_plus_psutil_pid_create_time")
    allocation_id: str = Field(min_length=32, max_length=32, pattern=r"^[a-f0-9]{32}$")
    lease_namespace: str = Field(min_length=1)
    host_id: str = Field(min_length=1)
    observer_worker_id: str = Field(min_length=1)
    allocation_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    process_set_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    process_count: int = Field(ge=1, strict=True)
    process_scope_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    scope_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    closure_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    observed_at: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def explicit_version(cls, value):
        if type(value) is not int:
            raise ValueError("Browser cleanup completion requires an explicit integer version")
        return value

    @field_validator("observed_at")
    @classmethod
    def require_timezone(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("Browser cleanup completion requires a timezone")
        return value
