"""Immutable settlement-only lineage; it never authorizes provider or vector work."""
from datetime import datetime
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel,ConfigDict,Field,field_validator,model_validator

from src.schemas.framework_approval import approval_value_hash


def embedding_settlement_task_id(origin_task_id,origin_attempt):
    return "embedding_settle_"+str(uuid5(NAMESPACE_URL,f"case-embedding-settlement:{origin_task_id}:{origin_attempt}"))


def embedding_execution_kind(row):
    kind=row.get("execution_kind")
    if kind is None:
        return "embedding"
    if kind not in {"embedding","settlement_only"}:
        raise ValueError("Embedding job execution kind is unsupported")
    return kind


class CaseEmbeddingSettlementAdmission(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True)
    schema_version:Literal[1]
    scope:Literal["case_embedding_settlement_admission_only"]
    task_id:str
    origin_task_id:str
    origin_attempt:int=Field(ge=1,strict=True)
    origin_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    source_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    producer_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    intent_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    operation_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    application_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    replica_sha256:str|None=Field(pattern=r"^[0-9a-f]{64}$")
    embedding_version:str
    embedding_dimension:int=Field(ge=1,strict=True)
    redis_key:str|None
    admitted_at:datetime
    asset_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("schema_version",mode="before")
    @classmethod
    def require_integer_version(cls,value):
        if type(value) is not int:
            raise ValueError("Settlement admission requires an explicit integer version")
        return value

    @model_validator(mode="after")
    def require_lineage(self):
        if (self.task_id!=embedding_settlement_task_id(self.origin_task_id,self.origin_attempt)
            or self.admitted_at.utcoffset() is None or self.asset_sha256!=approval_value_hash(
                self.model_dump(mode="json",exclude={"asset_sha256"}))):
            raise ValueError("Settlement admission differs from its original lineage")
        return self


class CaseEmbeddingSettlementReceipt(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True)
    schema_version:Literal[1]
    scope:Literal["case_embedding_successor_settlement_only"]
    task_id:str
    origin_task_id:str
    origin_attempt:int=Field(ge=1,strict=True)
    origin_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    admission_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    execution_attempt:int=Field(ge=1,strict=True)
    worker_id:str=Field(min_length=1)
    recorded_at:datetime
    receipt_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("schema_version",mode="before")
    @classmethod
    def require_integer_version(cls,value):
        if type(value) is not int:
            raise ValueError("Settlement receipt requires an explicit integer version")
        return value

    @model_validator(mode="after")
    def require_original(self):
        if (self.task_id!=embedding_settlement_task_id(self.origin_task_id,self.origin_attempt)
            or self.recorded_at.utcoffset() is None or self.receipt_sha256!=approval_value_hash(
                self.model_dump(mode="json",exclude={"receipt_sha256"}))):
            raise ValueError("Settlement receipt differs from its original identity")
        return self
