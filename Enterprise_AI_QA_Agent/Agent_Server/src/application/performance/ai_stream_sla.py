"""Reviewed AI criteria; counterparts are the original SLAConfig and stage metrics."""
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator


Threshold = Annotated[float, Field(strict=True, ge=0, allow_inf_nan=False)]
# One mapping for judgment and display. Rates use each stage's original full
# observation window, never an average of per-request output rates.
AI_STREAM_SLA_THRESHOLDS = (
    ("max_ttft_p95_ms", "ttft_ms", "p95", "upper", "TTFT P95 上限（ms）"),
    ("max_ttft_p99_ms", "ttft_ms", "p99", "upper", "TTFT P99 上限（ms）"),
    ("max_response_total_p95_ms", "response_total_ms", "p95", "upper", "总耗时 P95 上限（ms）"),
    ("max_response_total_p99_ms", "response_total_ms", "p99", "upper", "总耗时 P99 上限（ms）"),
    ("max_error_rate", "error_rate", None, "upper", "错误率上限（比例）"),
    ("min_completed_output_tokens_per_second", "completed_output_tokens_per_second", None,
        "lower", "完成请求输出 Token 吞吐下限（token/s）"),
)


class AIStreamSLA(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, revalidate_instances="always")

    schema_version: StrictInt = 1
    min_samples_per_stage: StrictInt = Field(ge=1)
    window_seconds: float | None = Field(default=None, strict=True, gt=0, allow_inf_nan=False,
        exclude_if=lambda value: value is None)
    min_samples_per_window: StrictInt | None = Field(default=None, ge=1, exclude_if=lambda value: value is None)
    max_ttft_p95_ms: Threshold | None = Field(default=None, exclude_if=lambda value: value is None)
    max_ttft_p99_ms: Threshold | None = Field(default=None, exclude_if=lambda value: value is None)
    max_response_total_p95_ms: Threshold | None = Field(default=None, exclude_if=lambda value: value is None)
    max_response_total_p99_ms: Threshold | None = Field(default=None, exclude_if=lambda value: value is None)
    max_error_rate: Threshold | None = Field(default=None, le=1, exclude_if=lambda value: value is None)
    min_completed_output_tokens_per_second: Threshold | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="after")
    def require_version_and_criteria(self):
        if self.schema_version != 1:
            raise ValueError("Unsupported AI stream SLA version")
        if (self.window_seconds is None) != (self.min_samples_per_window is None):
            raise ValueError("AI stream windows require frozen duration and a per-window sample floor")
        if not any(getattr(self, name) is not None for name, *_ in AI_STREAM_SLA_THRESHOLDS):
            raise ValueError("AI stream SLA requires an explicit criterion")
        return self
