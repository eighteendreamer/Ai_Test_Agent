"""Native SDK environment observations, separate from page data or execution grants."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class BrowserViewportObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    width: int = Field(ge=0, strict=True)
    height: int = Field(ge=0, strict=True)


class BrowserEnvironmentAllocationReference(BaseModel):
    model_config = ConfigDict(extra="forbid")
    allocation_id: str
    generation: int = Field(ge=1, strict=True)
    lease_namespace: str
    host_id: str


class BrowserEnvironmentObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    implementation_version: Literal["browser-environment-observation-v1"] = "browser-environment-observation-v1"
    scope: Literal["native_browser_environment_observation_only"] = "native_browser_environment_observation_only"
    acquisition: Literal["native_sdk"] = "native_sdk"
    execution_authority: Literal[False] = False
    observed_at: datetime
    session_name: str
    browser_type: str
    browser_version: str | None
    launch_channel: str | None
    os_system: str
    os_release: str
    viewport: BrowserViewportObservation | None
    allocation: BrowserEnvironmentAllocationReference | None

    @field_validator("execution_authority", mode="before")
    @classmethod
    def observation_only(cls, value):
        if value is not False:
            raise ValueError("Environment observations cannot grant execution authority")
        return value
