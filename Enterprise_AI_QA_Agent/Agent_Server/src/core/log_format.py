"""Log formatter that pins every correlation field onto every log line."""

from __future__ import annotations

import json
import logging
import sys

from src.core.request_context import CONTEXT_FIELDS, get_request_context

# 开发规范第四节要求的 12 个统一字段，按此顺序逐个渲染；缺任一字段就无法回答
# “哪个 Worker 领取、用了哪个资源、跑到哪一步”。
CORRELATION_FIELDS: tuple[str, ...] = (
    "request_id",
    "trace_id",
    "session_id",
    "turn_id",
    "run_id",
    "run_item_id",
    "attempt_id",
    "worker_id",
    "resource_id",
    "task_type",
    "queue",
    "status",
)

LOG_FORMAT = (
    "%(asctime)s %(levelname)s ["
    + " ".join(f"%({name})s" for name in CORRELATION_FIELDS)
    + "] %(name)s: %(message)s"
)
DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
DIAGNOSTIC_FIELDS = (
    "operator_credential_id", "operator_permission", "operator_auth_reason",
    "approval_id", "pending_approval_id",
    "task_id", "monitor_operation", "operation_seconds", "monitor_seconds", "error_type",
    "schema", "cancellation_count",
    "schema_component", "schema_mode", "schema_relation", "schema_reason",
    "resource_type", "fencing_token", "lease_renew_reason", "defer_reason",
    "lease_renew_operation_seconds",
    "lease_redis_time_ms", "lease_pttl_before_ms", "lease_pttl_after_ms",
    "application", "fallback", "request_count",
    "operation_id", "tool_job_id", "decision", "receipt_sha256",
    "execution_attempt", "previous_status",
    "reply_type", "result_count", "missing_distance_count", "null_distance_count", "reply_warning_count",
    "successor_task_id", "successor_status",
    "resource_lease_seconds", "since_resource_renew_seconds", "last_interrupt_poll_seconds",
    "resource_renew_wait_seconds", "resource_renew_interval_seconds",
    "runner_id", "assignment_id", "recovery_source", "recovery_reason",
    "dispatch_id", "task_count", "reason_code", "ignored_key_count",
    "automatic_retry_count", "automatic_retry_limit",
    "artifact_id", "task_status", "execution_id",
    "delivery_message_id", "delivery_stream", "heartbeat_operation", "heartbeat_failure_reason",
    "reclaim_idle_ms", "heartbeat_seconds", "touch_seconds", "successful_touches", "since_last_touch_seconds",
    "framework_release_revision", "framework_release_sha256",
    "binding_id", "runtime_kind", "owner_epoch", "authority_rejections", "authority_observed_at",
    "model_attempt_id", "budget_kind", "inflight_model_call_count", "attempt_count",
    "outcome_code", "owner_task_id", "owner_attempt_id",
    "graph_input_reservation_version", "model_budget_schema_version",
    "session_lease_expires_at", "owner_lease_expires_at", "owner_execution_state", "expected_owner_states",
    "authority_lock_seconds", "authority_check_seconds", "recovery_phase", "retry_count", "not_before_ms",
    "activity_event_count", "activity_boundary_index", "activity_event_id", "activity_event_sequence",
    "activity_status", "activity_observed_at", "activity_execution_returned", "automatic_replay",
    "activity_output_observed",
    "case_lease_expires_at", "case_lease_remaining_seconds", "case_lease_started_at", "case_heartbeat_at",
    "case_item_status", "case_expected_states",
    "start_steady_ns", "end_steady_ns",
    "event_count", "inserted_count", "receipt_write_count",
    "permission_pattern_count",
    "filesystem_boundary",
    "streaming_enabled",
    "archive_sha256", "size_bytes", "object_count", "created_count", "existing_count", "status_code",
    "docker_operation", "docker_failure_reason", "docker_exit_code", "docker_timeout_seconds",
    "ttft_ms", "response_total_ms", "output_tokens_per_second", "performance_limitation_count",
    "native_stream_logical_call_id", "native_stream_transport", "native_stream_failure_reason",
)


class ContextFormatter(logging.Formatter):
    """Render selected scalar diagnostics, never arbitrary LogRecord extras."""

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        diagnostics = {}
        for name in DIAGNOSTIC_FIELDS:
            if name in record.__dict__:
                value = record.__dict__[name]
                diagnostics[name] = value if type(value) in (str, int, float, bool, type(None)) else "<unsupported>"
        if diagnostics:
            rendered += " diagnostics=" + json.dumps(diagnostics, ensure_ascii=False, separators=(",", ":"))
        return rendered


class ContextFilter(logging.Filter):
    """Resolve correlation placeholders from the active RequestContext.

    Explicit ``extra`` values win only when the context has no value for the field,
    which keeps the ContextVar authoritative without hiding call-site overrides.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        context = get_request_context()
        for name in CONTEXT_FIELDS:
            value = getattr(context, name, None) if context is not None else None
            if value is None:
                value = record.__dict__.get(name)
            record.__dict__[name] = "" if value is None else str(value)
        record.__dict__.setdefault("status", "")
        return True


def configure_logging(level: int | str = logging.INFO) -> None:
    """Install the correlation formatter on the root logger's handlers.

    The filter is attached to handlers rather than the root logger because logger
    filters do not run for records propagated from child loggers.
    """
    root = logging.getLogger()
    if not root.handlers:
        root.addHandler(logging.StreamHandler(sys.stderr))
    formatter = ContextFormatter(LOG_FORMAT, datefmt=DATE_FORMAT)
    for handler in root.handlers:
        if not any(isinstance(existing, ContextFilter) for existing in handler.filters):
            handler.addFilter(ContextFilter())
        handler.setFormatter(formatter)
    root.setLevel(level)
