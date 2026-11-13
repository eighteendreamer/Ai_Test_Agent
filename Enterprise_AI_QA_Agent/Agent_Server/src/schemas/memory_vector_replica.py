"""Durable intent and confirmation for a PostgreSQL Memory Redis replica."""
from __future__ import annotations

import hashlib
import struct
from dataclasses import dataclass, field
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from src.infrastructure.storage_utils import serialize_datetime
from src.schemas.framework_approval import approval_value_hash
from src.schemas.memory import MemoryVectorRecord


def memory_vector_replica_metadata(source) -> dict[str, str]:
    metadata = source.metadata or {}
    return {
        "project_id": str(metadata.get("project_id") or ""),
        "case_version_id": str(metadata.get("case_version_id") or ""),
        "status": "stale" if source.stale else "active",
        "environment": str(metadata.get("environment") or ""),
    }


def memory_vector_source_sha256(source) -> str:
    return approval_value_hash({
        "memory_id": source.id,
        "embedding": list(source.embedding),
        "stale": source.stale,
        "metadata": dict(source.metadata or {}),
        "updated_at": serialize_datetime(source.updated_at),
    })


class MemoryVectorReplicaTarget(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    redis_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    index_name: str = Field(min_length=1)
    redis_key: str = Field(min_length=1)
    vector_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    metadata_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    def require_content(self, vector, metadata):
        vector_sha256 = hashlib.sha256(struct.pack(f"<{len(vector)}f", *vector)).hexdigest()
        if self.vector_sha256 != vector_sha256 or self.metadata_sha256 != approval_value_hash(metadata):
            raise ValueError("Memory replica target differs from its authoritative source")


class MemoryVectorReplicaIntent(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    scope: Literal["memory_vector_replica_only"]
    memory_id: str = Field(min_length=1)
    source_updated_at: datetime
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    embedding_version: str = Field(min_length=1)
    target: MemoryVectorReplicaTarget

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Memory replica intent requires an explicit integer version")
        return value

    @classmethod
    def from_source(cls, source, target):
        embedding_version = str((source.metadata or {}).get("embedding_version") or "")
        if not embedding_version or source.updated_at is None or not source.embedding:
            raise ValueError("Memory replica source is missing its vector version or revision")
        target.require_content(list(source.embedding), memory_vector_replica_metadata(source))
        return cls(schema_version=1, scope="memory_vector_replica_only", memory_id=source.id,
            source_updated_at=source.updated_at, source_sha256=memory_vector_source_sha256(source),
            embedding_version=embedding_version, target=target)


def memory_vector_replica_operation_id(source, target) -> str:
    intent = MemoryVectorReplicaIntent.from_source(source, target)
    return approval_value_hash(intent.model_dump(mode="json"))


class MemoryVectorReplicaReceipt(MemoryVectorReplicaIntent):
    replica_operation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    status: Literal["intent_recorded", "verified"]
    intent_at: datetime
    verified_at: datetime | None

    def original_intent(self):
        return MemoryVectorReplicaIntent.model_validate(
            self.model_dump(include=set(MemoryVectorReplicaIntent.model_fields))
        )

    def is_same_or_confirmation_of(self, earlier):
        """Only the original intent's terminal confirmation may advance a snapshot."""
        return self == earlier or (
            earlier.status == "intent_recorded" and self.status == "verified"
            and self.model_copy(update={"status": "intent_recorded", "verified_at": None}) == earlier
        )

    @model_validator(mode="after")
    def require_original_identity(self):
        if self.replica_operation_id != approval_value_hash(self.original_intent().model_dump(mode="json")):
            raise ValueError("Memory replica receipt identity differs from its original intent")
        if (self.status == "verified") != (self.verified_at is not None):
            raise ValueError("Memory replica receipt status has no matching observation time")
        return self


class MemoryVectorReplicaReconciliation(BaseModel):
    """Historical receipt/source observation; no live Redis or execution authority."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["memory_vector_replica_only"] = "memory_vector_replica_only"
    replica_operation_id: str
    observed_at: datetime
    snapshot_id: str
    receipt_store_present: bool
    source_store_present: bool
    receipt_recorded: bool = False
    source_row_present: bool = False
    source_matches: bool = False
    memory_id: str | None = None
    source_updated_at: datetime | None = None
    embedding_version: str | None = None
    receipt_status: Literal["intent_recorded", "verified"] | None = None
    historical_verified: bool = False
    verified_at: datetime | None = None
    status: Literal["not_recorded", "unknown", "receipt_verified", "drifted"]
    reason_code: Literal["receipt_store_missing", "receipt_not_recorded", "source_store_missing",
        "source_missing", "source_unembedded", "source_changed", "source_proof_mismatch",
        "target_proof_mismatch", "intent_unconfirmed", "receipt_source_verified"]
    target_checked: Literal[False] = False
    target_status: Literal["not_checked"] = "not_checked"
    automatic_replay_allowed: Literal[False] = False


@dataclass(frozen=True)
class MemoryVectorReplicaDiagnosticSnapshot:
    observation: MemoryVectorReplicaReconciliation
    receipt: MemoryVectorReplicaReceipt | None = field(repr=False)
    source: MemoryVectorRecord | None = field(repr=False)


class MemoryVectorReplicaTargetObservation(BaseModel):
    """Bounded cross-store observation; neither a commit nor repair permission."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["memory_vector_replica_target_observation_only"] = "memory_vector_replica_target_observation_only"
    source: MemoryVectorReplicaReconciliation
    source_recheck: MemoryVectorReplicaReconciliation | None = None
    target_checked: bool = False
    target_observed_at: datetime | None = None
    target_status: Literal["not_checked", "matching", "not_matching", "identity_mismatch", "unavailable", "incompatible", "unknown"]
    reason_code: Literal["source_not_verified", "target_identity_mismatch", "target_read_failed",
        "target_contract_mismatch", "target_identity_changed", "source_or_receipt_changed", "target_matches", "target_not_matching"]
    error_type: str | None = None
    automatic_replay_allowed: Literal[False] = False


class MemoryVectorReplicaRepairResult(BaseModel):
    """One explicit original-target repair; no graph or provider execution proof."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["memory_vector_replica_only"] = "memory_vector_replica_only"
    replica_operation_id: str
    memory_id: str
    source_updated_at: datetime
    redis_write_attempted: bool
    receipt_status: Literal["verified"] = "verified"
    automatic_replay_allowed: Literal[False] = False


class MemoryVectorReplicaTargetQueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_observation: MemoryVectorReplicaReconciliation
    receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def require_source_proof(self):
        if (self.source_observation.reason_code not in {"intent_unconfirmed", "receipt_source_verified"}
            or not self.source_observation.source_matches or self.source_observation.memory_id is None):
            raise ValueError("Memory target query request has no original source proof")
        return self

    @classmethod
    def from_snapshot(cls, snapshot):
        if (snapshot.receipt is None or snapshot.source is None
            or snapshot.observation.reason_code not in {"intent_unconfirmed", "receipt_source_verified"}):
            raise ValueError("Memory target query requires its original verified source")
        original, observed = snapshot.receipt, snapshot.observation
        if (MemoryVectorReplicaIntent.from_source(snapshot.source, original.target) != original.original_intent()
            or (observed.replica_operation_id, observed.memory_id, observed.source_updated_at,
                observed.embedding_version, observed.receipt_status, observed.historical_verified, observed.verified_at)
            != (original.replica_operation_id, original.memory_id, original.source_updated_at,
                original.embedding_version, original.status, original.status == "verified", original.verified_at)):
            raise ValueError("Memory target query snapshot differs from its original source or receipt")
        return cls(source_observation=snapshot.observation,
            receipt_sha256=approval_value_hash(snapshot.receipt.model_dump(mode="json")),
            source_sha256=memory_vector_source_sha256(snapshot.source),
            target_sha256=approval_value_hash(snapshot.receipt.target.model_dump(mode="json")))


class MemoryVectorReplicaTargetQueryRecord(BaseModel):
    """Durable bounded observation; a pending request never permits replay."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = Field(strict=True, ge=1, le=1)
    scope: Literal["memory_vector_replica_target_query_only"] = "memory_vector_replica_target_query_only"
    query_id: str = Field(min_length=1, max_length=128)
    replica_operation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    request: MemoryVectorReplicaTargetQueryRequest
    requested_at: datetime
    status: Literal["requested", "recorded"]
    observation: MemoryVectorReplicaTargetObservation | None = None
    recorded_at: datetime | None = None
    automatic_replay_allowed: Literal[False] = False

    @model_validator(mode="after")
    def require_original_query(self):
        if self.replica_operation_id != self.request.source_observation.replica_operation_id:
            raise ValueError("Memory target query differs from its original operation")
        completed = self.status == "recorded"
        if completed != (self.observation is not None) or completed != (self.recorded_at is not None):
            raise ValueError("Memory target query status has no matching result")
        if self.observation is not None and self.observation.source != self.request.source_observation:
            raise ValueError("Memory target query result differs from its frozen source observation")
        return self


class MemoryVectorReplicaTargetQueryLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["memory_vector_replica_target_query_history_only"] = "memory_vector_replica_target_query_history_only"
    replica_operation_id: str
    query_id: str
    query: MemoryVectorReplicaTargetQueryRecord | None
    automatic_replay_allowed: Literal[False] = False


class MemoryVectorReplicaRepairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source_observation: MemoryVectorReplicaReconciliation
    receipt_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    target_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    receipt_intent_at: datetime

    @classmethod
    def from_snapshot(cls, snapshot):
        bound = MemoryVectorReplicaTargetQueryRequest.from_snapshot(snapshot)
        if snapshot.receipt is None:
            raise ValueError("Memory repair requires its original receipt")
        return cls(**bound.model_dump(), receipt_intent_at=snapshot.receipt.intent_at)


class MemoryVectorReplicaRepairOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["memory_vector_replica_repair_outcome_only"] = "memory_vector_replica_repair_outcome_only"
    status: Literal["unknown", "completed"]
    result: MemoryVectorReplicaRepairResult | None = None
    error_type: str | None = None
    automatic_replay_allowed: Literal[False] = False

    @model_validator(mode="after")
    def require_outcome(self):
        if (self.status == "completed") != (self.result is not None):
            raise ValueError("Memory replica repair outcome differs from its terminal status")
        if self.status == "unknown" and not self.error_type:
            raise ValueError("Unknown Memory replica repair outcome requires an error type")
        return self


class MemoryVectorReplicaRepairRecord(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int = Field(strict=True, ge=1, le=1)
    scope: Literal["memory_vector_replica_repair_attempt_only"] = "memory_vector_replica_repair_attempt_only"
    repair_id: str = Field(min_length=1, max_length=128)
    replica_operation_id: str = Field(pattern=r"^[0-9a-f]{64}$")
    request: MemoryVectorReplicaRepairRequest
    requested_at: datetime
    status: Literal["requested", "unknown", "completed"]
    outcome: MemoryVectorReplicaRepairOutcome | None = None
    recorded_at: datetime | None = None
    automatic_replay_allowed: Literal[False] = False

    @model_validator(mode="after")
    def require_terminal_record(self):
        terminal = self.status in {"unknown", "completed"}
        if terminal != (self.outcome is not None) or terminal != (self.recorded_at is not None):
            raise ValueError("Memory replica repair record differs from its durable status")
        if self.outcome is not None and self.outcome.status != self.status:
            raise ValueError("Memory replica repair outcome status differs from its request")
        if self.replica_operation_id != self.request.source_observation.replica_operation_id:
            raise ValueError("Memory replica repair request differs from its original operation")
        if self.outcome is not None and self.outcome.result is not None:
            result, source = self.outcome.result, self.request.source_observation
            if (result.replica_operation_id, result.memory_id, result.source_updated_at) != (
                self.replica_operation_id, source.memory_id, source.source_updated_at):
                raise ValueError("Memory replica repair result differs from its frozen request")
        return self


class MemoryVectorReplicaRepairLookup(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    scope: Literal["memory_vector_replica_repair_history_only"] = "memory_vector_replica_repair_history_only"
    replica_operation_id: str
    repair_id: str
    repair: MemoryVectorReplicaRepairRecord | None
    automatic_replay_allowed: Literal[False] = False
