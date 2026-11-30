"""Server-configured personal credentials and their authenticated audit identity."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


OperatorPermission = Literal["api.access", "framework.approvals.adjudicate"]


class OperatorCredentialConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    credential_id: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    subject: str = Field(min_length=1, max_length=128)
    token_sha256: str = Field(pattern=r"^[0-9a-f]{64}$", repr=False)
    permissions: tuple[OperatorPermission, ...] = ()
    enabled: bool = Field(default=True, strict=True)
    expires_at: datetime | None = None

    @field_validator("subject")
    @classmethod
    def require_subject(cls, value):
        if not value.strip():
            raise ValueError("Operator subject cannot be blank")
        return value.strip()

    @field_validator("expires_at")
    @classmethod
    def utc_expiry(cls, value):
        if value is None:
            return None
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)


class OperatorPrincipal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    issuer: Literal["local"] = "local"
    subject: str
    credential_id: str
    permissions: tuple[OperatorPermission, ...]
    expires_at: datetime | None = Field(default=None, exclude=True)
