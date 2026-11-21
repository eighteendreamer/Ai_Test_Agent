"""Static inputs for the existing native browser automation workflow."""
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.schemas.browser_environment import BrowserViewportObservation


class BrowserTaskAction(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: Literal["click", "fill", "type", "press", "wait", "screenshot", "scroll"]
    selector: str = ""
    value: str = ""
    seconds: float | None = Field(default=None, ge=0, le=30)
    label: str = ""
    y: int | None = None

    @model_validator(mode="after")
    def executable_action(self):
        if self.type in {"click", "fill"} and not self.selector.strip():
            raise ValueError("Browser click/fill requires a selector")
        if self.type in {"type", "press"} and not self.value:
            raise ValueError("Browser type/press requires a value")
        return self


class BrowserTaskAssertion(BaseModel):
    model_config = ConfigDict(extra="forbid")
    description: str = Field(min_length=1)
    javascript: str = Field(min_length=1)
    operator: Literal["equals", "not_equals", "contains", "not_contains", "lt", "lte", "gt", "gte"] = "equals"
    expected: Any


class BrowserTaskDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")
    task_id: str = Field(min_length=1)
    name: str = ""
    target_url: str
    actions: list[BrowserTaskAction] = Field(default_factory=list)
    assertions: list[BrowserTaskAssertion] = Field(min_length=1)

    @model_validator(mode="after")
    def executable_target(self):
        target = urlsplit(self.target_url)
        if target.scheme not in {"http", "https"} or not target.hostname:
            raise ValueError("A fixed browser task requires an absolute HTTP target")
        if any(not entry.description.strip() or not entry.javascript.strip() for entry in self.assertions):
            raise ValueError("Browser assertions require an explicit description and expression")
        return self


class BrowserTaskLaunch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    browser: Literal["chromium", "chrome", "msedge", "edge", "firefox", "webkit"] | None = None
    viewport: BrowserViewportObservation | None = None
