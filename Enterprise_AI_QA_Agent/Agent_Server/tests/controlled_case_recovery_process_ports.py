"""Explicit test-process composition; no execution or recovery policy."""
from dataclasses import replace


def process_ports(settings, tasks, approval_capabilities=None, *, admission=False, writer=True):
    from src.runtime.controlled_case_settlement_recovery import ControlledCaseSettlementRecovery
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities

    caps = (FrameworkWorkerCapabilities("a" * 64, False) if approval_capabilities is None
        else FrameworkWorkerCapabilities(**approval_capabilities))
    caps = replace(caps, controlled_case_settlement_admission_available=admission and writer,
        controlled_case_settlement_available=not admission and writer,
        controlled_case_approval_settlement_recovery_available=approval_capabilities is not None and writer)
    source_options = {}
    if approval_capabilities is not None:
        from src.application.runtime.tool_job_service import ToolJobService
        from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
        from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
        from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
        from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
        from src.runtime.framework_approval_projection import FrameworkApprovalProjection
        from src.runtime.postgres_tool_job_store import PostgresToolJobStore

        jobs = ToolJobService(PostgresToolJobStore(settings))
        projection = FrameworkApprovalProjection(settings, sessions=tasks._sessions, jobs=jobs)
        waits = ControlledCaseApprovalWaits(tasks, projection=projection)
        continuation = ControlledCaseApprovalContinuations(ControlledCaseApprovalSubmission(waits))
        source_options["controlled_case_reader"] = ControlledCaseResultReader(tasks,
            approval_continuations=continuation, capabilities=caps)
    return ControlledCaseSettlementRecovery(tasks, **source_options), caps, source_options


def prohibit_read_writes(tasks):
    """Fail visibly if an ACK-only process tries to mutate or claim anything."""
    from src.application.test_runs.run_store import PostgresTestRunStore

    def forbidden(*args, **kwargs):
        raise AssertionError("Receipt-only process cannot claim, mutate, prepare or settle")
    for name in ("_claim_task_attempt", "_update_task_status", "_confirm_application_settlement", "_clear_lease"):
        setattr(tasks, name, forbidden)
    for name in ("_write_item", "_write_attempt", "_complete_locked_item_in_transaction"):
        setattr(PostgresTestRunStore, name, forbidden)
    tasks._sessions.append_event_in_transaction = forbidden
