"""Settlement admission is immutable lineage, never runtime execution authority."""
from datetime import datetime
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.schemas.framework_approval import approval_value_hash
from src.schemas.runtime_binding import RuntimeBinding


def settlement_recovery_task_id(origin_task_id: str, origin_attempt_id: str) -> str:
    return str(uuid5(NAMESPACE_URL, f"controlled-case:settlement:{origin_task_id}:{origin_attempt_id}"))


class ControlledCaseSettlementReference(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    origin_task_id: str = Field(min_length=1)
    origin_attempt_id: str = Field(min_length=1)
    run_item_execution_attempt_id: str = Field(min_length=1)
    admission_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="before")
    @classmethod
    def require_version(cls, value):
        if isinstance(value, dict) and type(value.get("schema_version", 1)) is not int:
            raise ValueError("Controlled settlement reference requires an integer version")
        return value


class ControlledCaseReparkReference(ControlledCaseSettlementReference):
    schema_version: Literal[2]
    scope: Literal["controlled_case_repark_reference_only"]


def parse_controlled_case_settlement_reference(value):
    if isinstance(value, ControlledCaseSettlementReference):
        value = value.model_dump(mode="json")
    reader = (ControlledCaseReparkReference if isinstance(value, dict)
        and value.get("schema_version") == 2 else ControlledCaseSettlementReference)
    return reader.model_validate(value)


class ControlledCaseSettlementAdmission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    scope: Literal["controlled_case_settlement_admission_only"]
    task_id: str = Field(min_length=1)
    origin_task_id: str = Field(min_length=1)
    origin_attempt_id: str = Field(min_length=1)
    origin_owner_epoch: int = Field(ge=1)
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_item_execution_attempt_id: str = Field(min_length=1)
    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    application_commit_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    assessment_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin_task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin_attempt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin_owner_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_item_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_item_attempt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    admitted_at: datetime
    asset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="before")
    @classmethod
    def require_version(cls, value):
        if isinstance(value, dict) and type(value.get("schema_version")) is not int:
            raise ValueError("Controlled settlement admission requires its explicit integer version")
        return value

    @model_validator(mode="after")
    def require_original(self):
        if (self.task_id != settlement_recovery_task_id(self.origin_task_id, self.origin_attempt_id)
            or self.admitted_at.utcoffset() is None
            or self.asset_sha256 != approval_value_hash(self.model_dump(mode="json", exclude={"asset_sha256"}))):
            raise ValueError("Controlled settlement admission differs from its immutable lineage")
        return self


class ControlledCaseReparkAdmission(BaseModel):
    """Retained-progress lineage, not an Assessment or parking receipt.

    No upstream counterpart (checked: settlement admission v1, original
    approval progress/repark, v4 §10.1–10.2): a lost physical producer must
    remain unchanged. Reuse its settlement task identity for this separate
    return outcome; this codec grants no owner or writer capability.
    """
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[2]
    scope: Literal["controlled_case_repark_admission_only"]
    task_id: str = Field(min_length=1)
    origin_task_id: str = Field(min_length=1)
    origin_attempt_id: str = Field(min_length=1)
    origin_owner_epoch: int = Field(ge=1, strict=True)
    root_task_id: str = Field(min_length=1)
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_item_execution_attempt_id: str = Field(min_length=1)
    input_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    root_wait_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    progress_asset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    model_ledger_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    pending_batch_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin_task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin_attempt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin_owner_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_item_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    run_item_attempt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    admitted_at: datetime
    asset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="before")
    @classmethod
    def require_version(cls, value):
        if isinstance(value, dict) and type(value.get("schema_version")) is not int:
            raise ValueError("Controlled repark admission requires its explicit integer version")
        return value

    @model_validator(mode="after")
    def require_original(self):
        if (self.task_id != settlement_recovery_task_id(self.origin_task_id, self.origin_attempt_id)
            or self.root_task_id in {self.origin_task_id, self.task_id}
            or self.admitted_at.utcoffset() is None
            or self.asset_sha256 != approval_value_hash(self.model_dump(mode="json", exclude={"asset_sha256"}))):
            raise ValueError("Controlled repark admission differs from its immutable progress lineage")
        return self


def parse_controlled_case_settlement_admission(value):
    if isinstance(value, (ControlledCaseSettlementAdmission, ControlledCaseReparkAdmission)):
        value = value.model_dump(mode="json")
    reader = (ControlledCaseReparkAdmission if isinstance(value, dict)
        and value.get("schema_version") == 2 else ControlledCaseSettlementAdmission)
    return reader.model_validate(value)


def parse_controlled_case_recovery_receipt(value):
    from src.schemas.controlled_case_approval_repark import ControlledCaseRecoveryApprovalReparkReceipt

    if isinstance(value, (ControlledCaseRecoverySettlementReceipt, ControlledCaseRecoveryApprovalReparkReceipt)):
        return value
    if isinstance(value, dict) and value.get("scope") == "controlled_case_recovery_approval_repark_only":
        return ControlledCaseRecoveryApprovalReparkReceipt.model_validate(value)
    return ControlledCaseRecoverySettlementReceipt.model_validate(value)


class ControlledCaseSettlementLease(BaseModel):
    """Worker-local task lease, deliberately not a RuntimeExecutionOwner."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    binding: RuntimeBinding
    task_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    attempt_no: int = Field(ge=1, strict=True)
    worker_id: str = Field(min_length=1)
    lease_token: str = Field(min_length=1, repr=False, exclude=True)
    reference: ControlledCaseReparkReference | ControlledCaseSettlementReference

    @field_validator("reference", mode="before")
    @classmethod
    def read_reference(cls, value):
        return parse_controlled_case_settlement_reference(value)

    @model_validator(mode="after")
    def require_scope(self):
        if (self.binding.runtime_kind != "langgraph" or self.task_id != settlement_recovery_task_id(
                self.reference.origin_task_id, self.reference.origin_attempt_id)):
            raise ValueError("Controlled settlement lease differs from its admitted lineage")
        return self


class ControlledCaseRecoverySettlementReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    scope: Literal["controlled_case_recovery_settlement_only"]
    task_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    origin_task_id: str = Field(min_length=1)
    origin_attempt_id: str = Field(min_length=1)
    origin_owner_epoch: int = Field(ge=1, strict=True)
    binding_fingerprint: str = Field(pattern=r"^[0-9a-f]{64}$")
    admission_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    assessment_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    result_id: str = Field(min_length=1)
    result_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    item_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    attempt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin_task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin_attempt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    origin_owner_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    settlement_task_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    settlement_attempt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    task_event_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    settled_at: datetime
    receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="before")
    @classmethod
    def require_version(cls, value):
        if isinstance(value, dict) and type(value.get("schema_version")) is not int:
            raise ValueError("Controlled recovery settlement requires an explicit integer version")
        return value

    @model_validator(mode="after")
    def require_original(self):
        if (self.task_id != settlement_recovery_task_id(self.origin_task_id, self.origin_attempt_id)
            or self.settled_at.utcoffset() is None or self.receipt_sha256 != approval_value_hash(
                self.model_dump(mode="json", exclude={"receipt_sha256"}))):
            raise ValueError("Controlled recovery settlement differs from its original receipt")
        return self
