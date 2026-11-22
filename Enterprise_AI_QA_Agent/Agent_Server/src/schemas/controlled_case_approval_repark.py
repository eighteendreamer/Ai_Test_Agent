"""Successor parking is separate from the immutable initial wait receipt."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.schemas.controlled_case_approval_wait import ControlledCaseApprovalWaitReceipt, ControlledCaseWaitEntry
from src.schemas.framework_approval import approval_value_hash


class ControlledCaseApprovalReparkReceipt(ControlledCaseApprovalWaitReceipt):
    scope: Literal["controlled_case_atomic_approval_repark_only"]
    origin_task_id: str = Field(min_length=1)
    parent_wait_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    state_asset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def require_successor(self):
        if self.task_id == self.origin_task_id:
            raise ValueError("Controlled re-park cannot replace its initial producer")
        return self


class ControlledCaseApprovalGenerationReparkReceipt(ControlledCaseApprovalReparkReceipt):
    schema_version: Literal[2]


class ControlledCaseRecoveryApprovalReparkReceipt(BaseModel):
    """A parking receipt written by the scoped recovery settlement Task.

    No upstream counterpart (checked: normal approval repark, recovery
    settlement, v4 §10.1–10.2): recovery has no replacement graph owner, so it
    records both the scoped writer and the expired original producer.
    """
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[2]
    scope: Literal["controlled_case_recovery_approval_repark_only"]
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    task_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    origin_task_id: str = Field(min_length=1)
    origin_attempt_id: str = Field(min_length=1)
    owner_epoch: int = Field(ge=1, strict=True)
    producer_task_id: str = Field(min_length=1)
    producer_attempt_id: str = Field(min_length=1)
    root_task_id: str = Field(min_length=1)
    parent_wait_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    state_asset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    admission_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_id: str = Field(min_length=1)
    run_item_id: str = Field(min_length=1)
    run_item_execution_attempt_id: str = Field(min_length=1)
    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    submission_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    model_ledger_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    batch: tuple[ControlledCaseWaitEntry, ...] = Field(min_length=1)
    task_claim_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    task_return_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    parked_at: datetime
    receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="before")
    @classmethod
    def require_version(cls, value):
        if isinstance(value, dict) and type(value.get("schema_version")) is not int:
            raise ValueError("Recovery approval repark requires its explicit integer version")
        return value

    @model_validator(mode="after")
    def require_original(self):
        if (self.parked_at.utcoffset() is None
            or self.task_id == self.producer_task_id or self.task_id == self.root_task_id
            or self.producer_task_id == self.root_task_id
            or self.receipt_sha256 != approval_value_hash(self.model_dump(mode="json", exclude={"receipt_sha256"}))):
            raise ValueError("Recovery approval repark differs from its scoped producer lineage")
        return self


def parse_controlled_case_approval_repark(value):
    if isinstance(value, ControlledCaseApprovalReparkReceipt):
        value = value.model_dump(mode='json')
    if isinstance(value, dict) and value.get("scope") == "controlled_case_recovery_approval_repark_only":
        reader = ControlledCaseRecoveryApprovalReparkReceipt
    else:
        reader = (ControlledCaseApprovalGenerationReparkReceipt if isinstance(value, dict)
            and value.get("schema_version") == 2 else ControlledCaseApprovalReparkReceipt)
    return reader.model_validate(value)
