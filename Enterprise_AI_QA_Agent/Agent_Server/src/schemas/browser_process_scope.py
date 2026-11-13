"""Creation lifecycle evidence only; never a Session or recording completion."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel,ConfigDict,Field,field_validator,model_validator

from src.schemas.browser_cleanup_query import BrowserProcessIdentity
from src.schemas.framework_approval import approval_value_hash


def browser_scope_allocation_hash(row):
    return approval_value_hash({key:row[key] for key in
        ("allocation_id","generation","lease_namespace","host_id","session_name","lease_record")})


class BrowserNativeScope(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True,frozen=True,hide_input_in_errors=True)
    scope_id:str=Field(pattern=r"^[0-9a-f]{32}$")
    method:Literal["windows_job_at_creation"]="windows_job_at_creation"
    owner:BrowserProcessIdentity


class BrowserNativeScopeClosure(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True,frozen=True,hide_input_in_errors=True)
    scope_id:str=Field(pattern=r"^[0-9a-f]{32}$")
    method:Literal["windows_job_wait_handles_and_accounting_zero"]="windows_job_wait_handles_and_accounting_zero"
    closed_at:datetime
    active_processes:int=Field(ge=0,le=0,strict=True)
    waited_processes:int=Field(ge=0,strict=True)
    spawned_roots:int=Field(ge=0,strict=True)

    @field_validator("closed_at")
    @classmethod
    def timezone_required(cls,value):
        if value.utcoffset() is None:
            raise ValueError("Native scope closure requires a timezone")
        return value


class BrowserAllocationProcessScope(BaseModel):
    model_config=ConfigDict(extra="forbid",strict=True,frozen=True,hide_input_in_errors=True)
    schema_version:Literal[1]=1
    scope_kind:Literal["browser_native_creation_lifecycle_only"]="browser_native_creation_lifecycle_only"
    allocation_sha256:str=Field(pattern=r"^[0-9a-f]{64}$")
    state:Literal["open","closed"]
    scope:BrowserNativeScope
    closure:BrowserNativeScopeClosure|None=None

    @field_validator("schema_version",mode="before")
    @classmethod
    def explicit_version(cls,value):
        if type(value) is not int:
            raise ValueError("Native scope requires an explicit integer version")
        return value

    @model_validator(mode="after")
    def closed_identity(self):
        if (self.state=="closed")!=(self.closure is not None):
            raise ValueError("Native scope closure differs from its state")
        if self.closure is not None and self.closure.scope_id!=self.scope.scope_id:
            raise ValueError("Native scope closure differs from its creation identity")
        return self
