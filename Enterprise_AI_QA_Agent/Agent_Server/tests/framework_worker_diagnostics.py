"""Opt-in evidence for spawned test Workers; never execution/recovery policy."""
from __future__ import annotations

from contextlib import contextmanager
import logging
import os
from time import monotonic


logger = logging.getLogger(__name__)


def agent_worker_process(settings, prefix, entered=None, release=None):
    """Apply the same evidence scope to the original, unbound Agent Worker."""
    with framework_worker_diagnostics() as started:
        from tests.test_agent_task_dispatch import _run_agent_worker

        if started is not None:
            logger.info("framework_test_worker_fixtures_loaded", extra={
                "worker_id": str(os.getpid()), "operation_seconds": monotonic() - started,
            })
        _run_agent_worker(settings, prefix, entered, release)


def framework_worker_process(
    settings,
    prefix,
    binding,
    pause_at,
    recovery_mode=None,
    tool_key="inspect_value",
    safe_tool=False,
    model_transport=None,
    model_url=None,
    worker_id=None,
    ordinary_before_approval=False,
):
    """Spawn through a light module, then import the real v2 Worker fixtures."""
    with framework_worker_diagnostics() as started:
        # spawn unpickles/imports the target module before invoking the target.
        # Keep the heavy fixture import inside the diagnostic scope.
        from tests.test_framework_task_control import _run_framework_worker

        if started is not None:
            logger.info("framework_test_worker_fixtures_loaded", extra={
                "worker_id": str(os.getpid()), "operation_seconds": monotonic() - started,
            })
        _run_framework_worker(
            settings,
            prefix,
            binding,
            pause_at,
            recovery_mode,
            tool_key=tool_key,
            safe_tool=safe_tool,
            model_transport=model_transport,
            model_url=model_url,
            worker_id=worker_id,
            ordinary_before_approval=ordinary_before_approval,
        )


def native_pause_resume_worker_process(settings, prefix, binding, result_key, ack_gate=None, settlement_only=False,
                                       finalization_gate=None, finalization_only=False, freeze_gate=None, pause_after_model=False,
                                       tool_key=None):
    """Run one persisted native pause resume through a fresh v2 Worker process."""
    with framework_worker_diagnostics() as started:
        from tests.test_framework_graph_input_asset import _run_native_pause_resume_worker

        if started is not None:
            logger.info("framework_test_worker_fixtures_loaded", extra={
                "worker_id": str(os.getpid()), "operation_seconds": monotonic() - started,
            })
        _run_native_pause_resume_worker(settings, prefix, binding, result_key, ack_gate, settlement_only,
            finalization_gate, finalization_only, freeze_gate, pause_after_model, tool_key)


def native_pause_control_api_process(settings, prefix, ready_key, stop_key):
    """Start reconstructed public pause/resume routes without a Worker."""
    with framework_worker_diagnostics():
        from tests.test_framework_pause_requests import _run_pause_control_api

        _run_pause_control_api(settings, prefix, ready_key, stop_key)


def release_context_worker_process(settings, prefix, configuration, source_release, directory, result_key, legacy,
        approval_mode=False, pause_key=None, kill_point="before_execution", result_only=False):
    """Keep cross-Turn release runtime reconstruction inside the diagnostic scope."""
    with framework_worker_diagnostics():
        from tests.test_framework_release_binding import _run_release_context_worker

        _run_release_context_worker(settings, prefix, configuration, source_release, directory, result_key, legacy,
            approval_mode=approval_mode, pause_key=pause_key, kill_point=kill_point, result_only=result_only)


def controlled_case_wait_worker_process(settings, config, prefix, raw, gate, mode):
    """Diagnose cold imports before entering the isolated formal Worker."""
    with framework_worker_diagnostics() as started:
        from tests.test_controlled_case_approval_wait_process import wait_worker

        if started is not None:
            logger.info("framework_test_worker_fixtures_loaded", extra={
                "worker_id": str(os.getpid()), "operation_seconds": monotonic() - started,
            })
        wait_worker(settings, config, prefix, raw, gate, mode)


def controlled_case_approval_worker_process(settings, config, prefix, raw, gate, mode):
    """Keep original approval producer imports inside the same bounded diagnostics."""
    with framework_worker_diagnostics() as started:
        from tests.controlled_case_approval_process_ports import approval_worker

        if started is not None:
            logger.info("framework_test_worker_fixtures_loaded", extra={
                "worker_id": str(os.getpid()), "operation_seconds": monotonic() - started})
        approval_worker(settings, config, prefix, raw, gate, mode)


@contextmanager
def framework_worker_diagnostics():
    from src.core.log_format import configure_logging

    enabled = os.environ.get("QA_FRAMEWORK_WORKER_DIAGNOSTICS") == "1"
    configure_logging("INFO" if enabled else "WARNING")
    if not enabled:
        yield None
        return

    started, worker_id = monotonic(), str(os.getpid())
    error_type = None
    logger.info("framework_test_worker_entered", extra={"worker_id": worker_id})
    try:
        # No native watchdog: it crashed this CPython build during imports.
        # Keep diagnostics to synchronous phase events (implementation record §107).
        yield started
    except BaseException as exc:
        error_type = type(exc).__name__
        raise
    finally:
        logger.info("framework_test_worker_exited", extra={"worker_id": worker_id,
            "operation_seconds": monotonic() - started, "error_type": error_type})
