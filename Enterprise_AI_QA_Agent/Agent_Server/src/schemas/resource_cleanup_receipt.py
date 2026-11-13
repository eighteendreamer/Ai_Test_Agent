"""Frozen cleanup facts and a result transition proof, never a replay grant."""
from datetime import datetime
import json
from typing import Any,Literal

from pydantic import BaseModel,ConfigDict,Field,field_validator,model_validator

from src.schemas.browser_cleanup_completion import BrowserCleanupCompletionObservation
from src.schemas.framework_approval import approval_value_hash


CLEANUP_RECEIPT_LEASE_FIELDS=("resource_id","resource_type","external_resource_id","project_id","session_id",
    "turn_id","run_id","run_item_id","attempt_id","worker_id","fencing_token","request_id","trace_id",
    "allocation_id","browser_process_pid","browser_process_created_at")


def cleanup_record_version(record):
    if not isinstance(record,dict):
        raise ValueError("Cleanup receipt record is malformed")
    version=record.get("receipt_schema_version",1)
    if type(version) is not int or version not in {1,2}:
        raise ValueError("Cleanup receipt record version is unsupported")
    return version


class CleanupReceiptSnapshot(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True,strict=True,hide_input_in_errors=True)
    task_id:str=Field(min_length=1)
    record:dict[str,Any]
    status:Literal["running","completed","skipped","failed"]
    worker_id:str=Field(min_length=1)
    attempts:int=Field(ge=1,strict=True)
    error_type:str|None
    updated_at:datetime
    completed_at:datetime|None

    @model_validator(mode="after")
    def safe_original(self):
        allowed=set(CLEANUP_RECEIPT_LEASE_FIELDS)|{"absence_observation","result_commit","receipt_schema_version"}
        cleanup_record_version(self.record)
        if set(self.record)-allowed:
            raise ValueError("Cleanup receipt snapshot contains fields outside its safe scope")
        if (self.updated_at.utcoffset() is None or self.completed_at is not None and self.completed_at.utcoffset() is None
            or (self.completed_at is not None)!=(self.status in {"completed","skipped"})
            or self.status!="failed" and self.error_type is not None):
            raise ValueError("Cleanup receipt snapshot has an incoherent outcome")
        return self


class CleanupResultCommit(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True,strict=True,hide_input_in_errors=True)
    schema_version:Literal[1,2]
    scope:Literal["resource_cleanup_result_commit_only"]
    method:Literal["adapter_return","docker_absence_query","browser_native_scope_absence"]
    task_id:str=Field(min_length=1)
    worker_id:str=Field(min_length=1)
    attempts:int=Field(ge=1,strict=True)
    status:Literal["completed","skipped","failed"]
    original_receipt:dict[str,Any]
    original_receipt_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    result_receipt_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    receipt_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("schema_version",mode="before")
    @classmethod
    def explicit_version(cls,value):
        if type(value) is not int:
            raise ValueError("Cleanup result commit requires an integer version")
        return value

    @model_validator(mode="after")
    def intact(self):
        source=CleanupReceiptSnapshot.model_validate_json(json.dumps(self.original_receipt))
        if (source.status!="running" or "result_commit" in source.record
            or source.task_id!=self.task_id or source.worker_id!=self.worker_id or source.attempts!=self.attempts
            or self.original_receipt_sha256!=approval_value_hash(self.original_receipt)
            or self.receipt_sha256!=approval_value_hash(self.model_dump(mode="json",exclude={"receipt_sha256"}))
            or (self.method=="browser_native_scope_absence")!=(self.schema_version==2)):
            raise ValueError("Cleanup result commit identity differs")
        return self


def cleanup_snapshot(value):
    return CleanupReceiptSnapshot.model_validate_json(json.dumps(value))


def _result_record_matches(original,result,method):
    if method=="adapter_return":
        return result==original
    if "absence_observation" in original or not isinstance(result.get("absence_observation"),dict):
        return False
    if method=="docker_absence_query":
        absence=result["absence_observation"]
        return (original.get("resource_type")=="docker"
            and absence.get("schema_version")==1 and absence.get("scope")=="docker_container_absence_only"
            and absence.get("container_id")==original.get("external_resource_id")
            and absence.get("allocation_id")==original.get("allocation_id")
            and {key:value for key,value in result.items() if key!="absence_observation"}==original)
    if method=="browser_native_scope_absence":
        try:
            absence=BrowserCleanupCompletionObservation.model_validate_json(json.dumps(result["absence_observation"]))
        except (TypeError,ValueError):
            return False
        return (original.get("resource_type")=="browser" and original.get("browser_process_pid") is None
            and original.get("browser_process_created_at") is None
            and absence.allocation_id==original.get("allocation_id")
            and {key:value for key,value in result.items() if key!="absence_observation"}==original)
    return False


def cleanup_result_commit(original,result,*,method="adapter_return"):
    before,after=cleanup_snapshot(original),cleanup_snapshot(result)
    mutable={"status","error_type","updated_at","completed_at"}
    if (before.status!="running" or after.status=="running" or "result_commit" in before.record
        or not _result_record_matches(original["record"],result["record"],method)
        or any(result.get(key)!=value for key,value in original.items() if key not in mutable|{"record"})):
        raise ValueError("Cleanup result commit differs from its running original")
    version=2 if method=="browser_native_scope_absence" else 1
    data=dict(schema_version=version,scope="resource_cleanup_result_commit_only",method=method,task_id=after.task_id,
        worker_id=after.worker_id,attempts=after.attempts,status=after.status,
        original_receipt=original,
        original_receipt_sha256=approval_value_hash(original),result_receipt_sha256=approval_value_hash(result))
    return CleanupResultCommit(**data,receipt_sha256=approval_value_hash(data)).model_dump(mode="json")


def validate_cleanup_result_commit(row):
    record=row.get("record")
    version=cleanup_record_version(record)
    if "result_commit" not in record:
        if version==2 and row.get("status")!="running":
            raise ValueError("Cleanup receipt is missing its required result commit")
        return None  # Historical rows never receive a fabricated transition proof.
    proof=record["result_commit"]
    commit=CleanupResultCommit.model_validate_json(json.dumps(proof))
    original=row.get("original")
    if not isinstance(original,dict):
        raise ValueError("Cleanup result commit requires its complete SQL postimage")
    cleanup_snapshot(original)
    plain={**original,"record":{key:value for key,value in original["record"].items() if key!="result_commit"}}
    immutable={key:value for key,value in commit.original_receipt.items()
        if key not in {"status","error_type","updated_at","completed_at","record"}}
    if (commit.result_receipt_sha256!=approval_value_hash(plain) or commit.task_id!=row["task_id"]
        or commit.worker_id!=row["worker_id"] or commit.attempts!=row["attempts"] or commit.status!=row["status"]
        or not _result_record_matches(commit.original_receipt["record"],plain["record"],commit.method)
        or any(plain.get(key)!=value for key,value in immutable.items())):
        raise ValueError("Cleanup result commit differs from its complete receipt")
    return commit


def frozen_cleanup_query_receipt(sha256,snapshot,current):
    """One origin rule for legacy and snapshot queries, without dropping fields."""
    commit=validate_cleanup_result_commit(current)
    if approval_value_hash(current["original"])==sha256:
        original=current["original"]
    elif commit is not None and commit.original_receipt_sha256==sha256:
        original=commit.original_receipt
    else:
        raise ValueError("Cleanup query original receipt identity has no committed transition")
    if cleanup_snapshot(original).status not in {"running","failed"} or snapshot is not None and snapshot!=original:
        raise ValueError("Cleanup query frozen receipt identity differs")
    return original
