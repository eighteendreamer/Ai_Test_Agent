"""A committed physical vector row, bound to its original provider evidence."""
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


class CaseEmbeddingApplication(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    scope: Literal["case_embedding_application_only"]
    operation_id: str
    operation_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    vector_table: str
    row_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    applied_at: datetime

    @field_validator("schema_version", mode="before")
    @classmethod
    def require_integer_version(cls, value):
        if type(value) is not int:
            raise ValueError("Case embedding application requires an integer version")
        return value
