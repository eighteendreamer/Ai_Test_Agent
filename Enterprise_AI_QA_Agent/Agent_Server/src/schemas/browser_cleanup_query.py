"""Browser process absence is not Session, recording or cleanup completion."""
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel,ConfigDict,Field,FiniteFloat,TypeAdapter,field_validator,model_validator,model_serializer

from src.schemas.framework_approval import approval_value_hash
from src.schemas.resource_cleanup_receipt import cleanup_snapshot,CLEANUP_RECEIPT_LEASE_FIELDS


def browser_allocation_fingerprint(row):
    # All immutable allocation authority, without exposing the stored lease token.
    return approval_value_hash({key:row[key] for key in ("allocation_id","generation","lease_namespace",
        "host_id","session_name","lease_record","processes")})


class BrowserProcessIdentity(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True,strict=True)
    pid:int=Field(ge=1,strict=True)
    created_at:FiniteFloat=Field(gt=0)


browser_process_identities=TypeAdapter(list[BrowserProcessIdentity])


def browser_cleanup_process_records(allocation,lease):
    """One process from the cleanup intent, or the allocation's original set."""
    target=lease.browser_process
    if target is not None:
        return [target.model_dump()]
    browser_process_identities.validate_python(allocation["processes"])
    return allocation["processes"]  # Keep the exact original JSON and schema3 hash.


class BrowserCleanupTargetQueryRequest(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True,strict=True,hide_input_in_errors=True)
    schema_version:Literal[3,4,5,6]
    scope:Literal["resource_cleanup_target_query_only"]
    method:Literal["psutil_allocation_pid_create_time"]
    lease:dict[str,Any]
    lease_namespace:str=Field(min_length=1)
    observer_worker_id:str=Field(min_length=1)
    host_id:str=Field(min_length=1)
    allocation_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    process_set_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    process_count:int=Field(ge=0,strict=True)
    original_receipt_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    original_receipt:dict[str,Any]|None=None

    @field_validator("schema_version",mode="before")
    @classmethod
    def explicit_version(cls,value):
        if type(value) is not int:
            raise ValueError("Browser query requires an explicit integer version")
        return value

    @model_validator(mode="after")
    def require_browser(self):
        if self.lease.get("resource_type")!="browser" or "lease_token" in self.lease:
            raise ValueError("Browser query has no original safe lease identity")
        targeted=self.lease.get("browser_process_pid") is not None or self.lease.get("browser_process_created_at") is not None
        if (self.schema_version in {4,6})!=targeted:
            raise ValueError("Browser query version differs from its process target")
        if targeted:
            BrowserProcessIdentity(pid=self.lease.get("browser_process_pid"),created_at=self.lease.get("browser_process_created_at"))
        if (self.schema_version>=5)!=(self.original_receipt is not None):
            raise ValueError("Browser query version differs from its frozen receipt")
        if self.original_receipt is not None:
            snapshot=cleanup_snapshot(self.original_receipt)
            if (snapshot.status not in {"running","failed"} or approval_value_hash(self.original_receipt)!=self.original_receipt_sha256
                or any(snapshot.record.get(key)!=self.lease.get(key) for key in CLEANUP_RECEIPT_LEASE_FIELDS)):
                raise ValueError("Browser query frozen receipt identity differs")
        return self

    @model_serializer(mode="wrap")
    def preserve_original_format(self,handler):
        data=handler(self)
        if self.schema_version<5:
            data.pop("original_receipt",None)
        return data


class BrowserResourceAbsenceObservation(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True,strict=True)
    schema_version:Literal[1,2]=1
    scope:Literal["browser_bound_process_set_absence_only","browser_cleanup_process_instance_absence_only"]="browser_bound_process_set_absence_only"
    method:Literal["psutil_allocation_pid_create_time"]="psutil_allocation_pid_create_time"
    allocation_id:str=Field(pattern=r"^[0-9a-f]{32}$")
    lease_namespace:str=Field(min_length=1)
    host_id:str=Field(min_length=1)
    observer_worker_id:str=Field(min_length=1)
    allocation_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    process_set_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    process_count:int=Field(ge=1,strict=True)
    observed_at:datetime

    @model_validator(mode="after")
    def process_scope(self):
        targeted=self.scope=="browser_cleanup_process_instance_absence_only"
        if (self.schema_version==2)!=targeted or targeted and self.process_count!=1:
            raise ValueError("Browser absence version differs from its process scope")
        return self

    @field_validator("schema_version",mode="before")
    @classmethod
    def explicit_version(cls,value):
        return BrowserCleanupTargetQueryRequest.explicit_version(value)

    @field_validator("observed_at")
    @classmethod
    def timezone_required(cls,value):
        if value.utcoffset() is None:
            raise ValueError("Browser observation requires a timezone")
        return value


class BrowserResourceQueryObservation(BaseModel):
    model_config=ConfigDict(extra="forbid",frozen=True,strict=True)
    schema_version:Literal[1]=1
    scope:Literal["browser_cleanup_target_query_only"]="browser_cleanup_target_query_only"
    status:Literal["absent","present","unknown"]
    reason_code:Literal["processes_absent","process_present","identity_unavailable","host_mismatch",
        "allocation_identity_mismatch","launch_unconfirmed","process_identity_unavailable","query_failed"]
    observed_at:datetime
    error_type:str|None=Field(default=None,min_length=1)
    absence_observation:BrowserResourceAbsenceObservation|None=None

    @field_validator("schema_version",mode="before")
    @classmethod
    def explicit_version(cls,value):
        return BrowserCleanupTargetQueryRequest.explicit_version(value)

    @field_validator("observed_at")
    @classmethod
    def timezone_required(cls,value):
        return BrowserResourceAbsenceObservation.timezone_required(value)

    @model_validator(mode="after")
    def coherent_result(self):
        expected={"processes_absent":"absent","process_present":"present"}.get(self.reason_code,"unknown")
        if (self.status!=expected or (self.status=="absent")!=(self.absence_observation is not None)
            or (self.reason_code=="query_failed")!=(self.error_type is not None)
            or self.absence_observation is not None and self.observed_at!=self.absence_observation.observed_at):
            raise ValueError("Browser target query differs from its evidence scope")
        return self

    @property
    def cleanup_completion_observation(self):
        return None  # Process absence carries no Session/recording projection proof.
