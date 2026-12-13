"""Public result evidence shared by regression views and fixed planning inputs."""
from __future__ import annotations

import logging
import re
from datetime import datetime
from typing import Any

from src.application.security.output_safety_policy import OutputSafetyPolicy
from src.schemas.run_management import RegressionVerificationSummary, TestCaseResultRecord
from src.schemas.session import VerificationStatus

logger = logging.getLogger(__name__)
_SAFETY = OutputSafetyPolicy()
_STATUSES = {status.value for status in VerificationStatus}
_WINDOWS_PATH_PATTERN = re.compile(r"(?i)(?:^|[\s;,(])(?:[a-z]:[\\/])")
_INTERNAL_LOCATION_KEYS = {
    "path",
    "uri",
    "local_path",
    "storage_uri",
    "object_uri",
    "rustfs_uri",
}
_REDACTED = object()


def _non_negative_int(value: object) -> int:
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError, OverflowError):
        return 0


def _optional_datetime(value: object) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def _contains_internal_location(value: str) -> bool:
    normalized = value.strip().lower()
    return (
        "rustfs://" in normalized
        or "file://" in normalized
        or bool(_WINDOWS_PATH_PATTERN.search(value))
    )


def public_text(value: object, *, fallback: str) -> str:
    text = value.strip() if isinstance(value, str) else ""
    if not text or _contains_internal_location(text):
        return fallback
    return _SAFETY.sanitize_text(text)[0]


def public_metrics(metrics: dict[str, Any]) -> dict[str, Any]:
    value = _public_metric_value(_SAFETY.sanitize_for_audit(metrics))
    return value if isinstance(value, dict) else {}


def _public_metric_value(value: Any) -> Any:
    if isinstance(value, dict):
        public = {}
        for raw_key, child in value.items():
            key = str(raw_key)
            normalized_key = key.strip().lower()
            if (
                normalized_key in _INTERNAL_LOCATION_KEYS
                or normalized_key.endswith("_path")
                or normalized_key.endswith("_uri")
            ):
                continue
            public_child = _public_metric_value(child)
            if public_child is not _REDACTED:
                public[key] = public_child
        return public
    if isinstance(value, list):
        public_items = [_public_metric_value(item) for item in value]
        return [item for item in public_items if item is not _REDACTED]
    if isinstance(value, str) and _contains_internal_location(value):
        return _REDACTED
    return value


def public_result_text(summary: str, error_message: str | None) -> dict[str, str | None]:
    return {
        "summary": public_text(summary, fallback="Failure details redacted"),
        "error_message": public_text(error_message, fallback="Internal location redacted")
        if error_message else None,
    }


def public_verifications(result: TestCaseResultRecord) -> list[RegressionVerificationSummary]:
    values = result.actual.get("verification_results")
    if not isinstance(values, list):
        return []
    linked = set(result.verification_ids)
    unique: dict[str, RegressionVerificationSummary | None] = {}
    for value in values:
        if not isinstance(value, dict):
            continue
        key, status = value.get("id"), value.get("status")
        if (not isinstance(key, str) or not key.strip() or key not in linked
                or not isinstance(status, str) or status not in _STATUSES):
            continue
        summary = RegressionVerificationSummary(
            id=key,
            verifier=public_text(value.get("verifier"), fallback="verification"),
            status=status,
            summary=public_text(value.get("summary"), fallback="Verification details redacted"),
            assertion_count=_non_negative_int(value.get("assertion_count")),
            passed_count=_non_negative_int(value.get("passed_count")),
            failed_count=_non_negative_int(value.get("failed_count")),
            created_at=_optional_datetime(value.get("created_at")),
        )
        # Never choose a verdict by arrival order when the same ID disagrees.
        if unique.setdefault(key, summary) != summary:
            unique[key] = None
    conflicts = sum(entry is None for entry in unique.values())
    if conflicts:
        logger.warning("regression_verification_conflict", extra={
            "result_id": result.id, "conflict_count": conflicts,
        })
    return [entry for entry in unique.values() if entry is not None]


def planning_result_fields(result: TestCaseResultRecord) -> dict[str, Any]:
    return {
        "status": result.status,
        **public_result_text(result.summary, result.error_message),
        "verification_results": [entry.model_dump(mode="json") for entry in public_verifications(result)],
    }
