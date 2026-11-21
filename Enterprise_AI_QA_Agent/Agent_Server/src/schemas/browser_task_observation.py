"""Typed page observations recorded by the existing fixed browser executor."""
from typing import Any
from pydantic import BaseModel, ConfigDict, Field


class BrowserTaskPageObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    index: int = Field(ge=0, strict=True)
    actual: Any
    page_url: str = Field(min_length=1)
    session_name: str = Field(min_length=1)
    allocation_id: str = Field(min_length=1)
