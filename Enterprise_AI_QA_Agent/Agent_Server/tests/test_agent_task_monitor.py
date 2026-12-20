"""Monitor failure provenance must survive without logging capabilities/payloads."""
from __future__ import annotations

import asyncio
import io
import json
import logging
from types import SimpleNamespace

import pytest

from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.runtime.store import ContinuationLeaseLostError
from src.runtime.task_deferred import TaskDeferred


@pytest.fixture(autouse=True)
def monitor_log_level(caplog):
    caplog.set_level(logging.INFO, logger="src.application.orchestration.agent_task_dispatcher")


@pytest.mark.asyncio
@pytest.mark.parametrize("operation,error_type,event", [
    ("resource_rejected", ContinuationLeaseLostError, "agent_task_resource_renew_failed"),
    ("resource_error", TimeoutError, "agent_task_resource_renew_failed"),
    ("interrupt_poll", LookupError, "agent_task_interrupt_poll_failed"),
    ("interrupt_apply", RuntimeError, "agent_task_interrupt_apply_failed"),
])
async def test_monitor_failure_logs_its_original_operation_without_exposing_inputs(caplog, operation, error_type, event):
    private = "fixture-private-diagnostic-input"
    failure = error_type(private)
    calls = []

    async def renew(lease, *, lease_seconds):
        calls.append("renew")
        if operation == "resource_error":
            raise failure
        return operation != "resource_rejected"

    async def interrupt_requested(task_id):
        calls.append("interrupt_poll")
        if operation == "interrupt_poll":
            raise failure
        return True

    def request_interrupt(*args):
        calls.append("interrupt_apply")
        raise failure

    settings = SimpleNamespace(orchestration=SimpleNamespace(
        resource_default_lease_seconds=3, agent_task_control_poll_seconds=.001))
    dispatcher = AgentTaskDispatcher(settings, SimpleNamespace(interrupt_requested=interrupt_requested),
        SimpleNamespace(_runtime_service=SimpleNamespace(request_interrupt=request_interrupt)),
        SimpleNamespace(renew=renew))
    task = SimpleNamespace(id="diagnostic-task", attempt_id="diagnostic-attempt", worker_id="diagnostic-worker",
        session_id="diagnostic-session", input={"private": private}, lease_token=private)
    lease = SimpleNamespace(resource_id="diagnostic-slot", lease_token=private)
    with pytest.raises(error_type) as captured:
        await dispatcher._monitor(task, lease, asyncio.Event())
    if operation != "resource_rejected":
        assert captured.value is failure
    records = [record for record in caplog.records if record.getMessage() == event]
    assert len(records) == 1
    record, = records
    assert record.task_id == task.id and record.attempt_id == task.attempt_id
    assert record.worker_id == task.worker_id and record.resource_id == lease.resource_id
    assert record.monitor_operation == ("resource_renew" if operation.startswith("resource") else operation)
    assert record.error_type == error_type.__name__
    assert record.operation_seconds >= 0 and record.monitor_seconds >= record.operation_seconds
    assert record.exc_info is None and private not in repr(record.__dict__)
    assert calls == ["renew", *([] if operation.startswith("resource") else ["interrupt_poll"]),
        *(["interrupt_apply"] if operation == "interrupt_apply" else [])]


@pytest.mark.asyncio
async def test_monitor_failure_carries_resource_renewal_classification(caplog):
    async def renew_with_diagnostics(lease, *, lease_seconds):
        return SimpleNamespace(renewed=False, reason="lease_missing", operation_seconds=1.25,
            redis_time_ms=1_795_552_201_234, pttl_before_ms=-2, pttl_after_ms=-2)

    settings = SimpleNamespace(orchestration=SimpleNamespace(
        resource_default_lease_seconds=3, agent_task_control_poll_seconds=.001))
    dispatcher = AgentTaskDispatcher(settings, None, None,
        SimpleNamespace(renew=lambda **kwargs: False, renew_with_diagnostics=renew_with_diagnostics))
    task = SimpleNamespace(id="diagnostic-task", attempt_id="diagnostic-attempt", worker_id="diagnostic-worker")

    with pytest.raises(ContinuationLeaseLostError):
        await dispatcher._monitor(task, SimpleNamespace(resource_id="diagnostic-slot"), asyncio.Event())

    record, = [item for item in caplog.records if item.getMessage() == "agent_task_resource_renew_failed"]
    assert record.lease_renew_reason == "lease_missing"
    assert record.lease_renew_operation_seconds == pytest.approx(1.25)
    assert record.lease_redis_time_ms == 1_795_552_201_234
    assert record.lease_pttl_before_ms == record.lease_pttl_after_ms == -2


@pytest.mark.asyncio
async def test_monitor_failure_classifies_resource_renewal_exception(caplog):
    async def renew_with_diagnostics(lease, *, lease_seconds):
        raise TimeoutError("fixture-private-redis-timeout")

    settings = SimpleNamespace(orchestration=SimpleNamespace(
        resource_default_lease_seconds=3, agent_task_control_poll_seconds=.001))
    dispatcher = AgentTaskDispatcher(settings, None, None,
        SimpleNamespace(renew=lambda *args, **kwargs: False,
            renew_with_diagnostics=renew_with_diagnostics))
    task = SimpleNamespace(id="diagnostic-task", attempt_id="diagnostic-attempt", worker_id="diagnostic-worker")

    with pytest.raises(TimeoutError):
        await dispatcher._monitor(task, SimpleNamespace(resource_id="diagnostic-slot"), asyncio.Event())

    record, = [item for item in caplog.records if item.getMessage() == "agent_task_resource_renew_failed"]
    assert record.lease_renew_reason == "renew_exception"
    assert record.lease_renew_operation_seconds >= 0
    assert "fixture-private-redis-timeout" not in repr(record.__dict__)


@pytest.mark.asyncio
async def test_monitor_success_keeps_renewing_but_applies_an_interrupt_once(caplog):
    stop = asyncio.Event()
    renewed, polls, interrupts = [], [], []

    async def renew(lease, *, lease_seconds):
        renewed.append(lease_seconds)
        if len(renewed) == 3:
            stop.set()
        return True

    async def interrupt_requested(task_id):
        polls.append(task_id)
        return True

    settings = SimpleNamespace(orchestration=SimpleNamespace(
        resource_default_lease_seconds=3, agent_task_control_poll_seconds=.001))
    task = SimpleNamespace(id="task", session_id="session", worker_id="worker", attempt_id="attempt")
    dispatcher = AgentTaskDispatcher(settings, SimpleNamespace(interrupt_requested=interrupt_requested),
        SimpleNamespace(_runtime_service=SimpleNamespace(request_interrupt=lambda *args: interrupts.append(args))),
        SimpleNamespace(renew=renew))
    await dispatcher._monitor(task, SimpleNamespace(resource_id="slot"), stop)
    assert renewed == [3, 3, 3] and polls == [task.id]
    assert interrupts == [(task.session_id, "User requested task interruption")]
    started, applied = caplog.records
    assert started.message == "agent_task_resource_monitor_started"
    assert (started.task_id, started.worker_id, started.resource_id) == (task.id, task.worker_id, "slot")
    assert applied.message == "agent_task_interrupt_applied"


@pytest.mark.asyncio
async def test_already_stopped_monitor_does_not_renew_or_report_a_failure(caplog):
    stop = asyncio.Event()
    stop.set()
    settings = SimpleNamespace(orchestration=SimpleNamespace(
        resource_default_lease_seconds=3, agent_task_control_poll_seconds=.001))
    await AgentTaskDispatcher(settings, None, None, None)._monitor(None, None, stop)
    assert not caplog.records


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resource_renew", "interrupt_poll"])
async def test_monitor_cancellation_remains_cancellation_without_a_failure_log(caplog, operation):
    entered = asyncio.Event()

    async def block():
        entered.set()
        await asyncio.Event().wait()

    async def renew(lease, *, lease_seconds):
        if operation == "resource_renew":
            await block()
        return True

    async def interrupt_requested(task_id):
        await block()

    settings = SimpleNamespace(orchestration=SimpleNamespace(
        resource_default_lease_seconds=3, agent_task_control_poll_seconds=.001))
    dispatcher = AgentTaskDispatcher(settings, SimpleNamespace(interrupt_requested=interrupt_requested), None,
        SimpleNamespace(renew=renew))
    task = SimpleNamespace(id="task", worker_id="worker", attempt_id="attempt")
    monitor = asyncio.create_task(dispatcher._monitor(task, SimpleNamespace(resource_id="slot"), asyncio.Event()))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        monitor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await monitor
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
    assert caplog.messages == ["agent_task_resource_monitor_started"]


def test_configured_log_handler_renders_monitor_diagnostics_but_not_arbitrary_extra(monkeypatch):
    from src.core.log_format import configure_logging

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    root = logging.getLogger()
    monkeypatch.setattr(root, "handlers", [handler])
    configure_logging(root.level)
    logger = logging.getLogger("src.application.orchestration.agent_task_dispatcher")
    expected = {"task_id": "diagnostic-task", "monitor_operation": "resource_renew", "operation_seconds": 3.25,
        "monitor_seconds": 4.75, "error_type": "TimeoutError", "operation_id": "embedding-operation",
        "resource_lease_seconds": 3,
        "since_resource_renew_seconds": 4.0, "last_interrupt_poll_seconds": 3.5}
    private = "fixture-private-diagnostic-input"
    logger.warning("agent_task_resource_renew_failed", extra={**expected,
        "owner_token": private, "payload": {"private": private}})
    logger.warning("ordinary_event", extra={"owner_token": private})
    lines = stream.getvalue().splitlines()
    assert len(lines) == 2 and private not in stream.getvalue()
    assert "agent_task_resource_renew_failed diagnostics=" in lines[0]
    assert json.loads(lines[0].split(" diagnostics=", 1)[1]) == expected
    assert lines[1].endswith(": ordinary_event")


@pytest.mark.asyncio
async def test_monitor_failure_reports_previous_success_and_poll_duration(monkeypatch, caplog):
    import src.application.orchestration.agent_task_dispatcher as module

    now, renewals = 0.0, 0

    async def renew(lease, *, lease_seconds):
        nonlocal now, renewals
        now += .25
        renewals += 1
        return renewals == 1

    async def interrupt_requested(task_id):
        nonlocal now
        now += 4
        return False

    monkeypatch.setattr(module, "perf_counter", lambda: now)
    settings = SimpleNamespace(orchestration=SimpleNamespace(
        resource_default_lease_seconds=3, agent_task_control_poll_seconds=.001))
    dispatcher = AgentTaskDispatcher(settings, SimpleNamespace(interrupt_requested=interrupt_requested), None,
        SimpleNamespace(renew=renew))
    task = SimpleNamespace(id="task", attempt_id="attempt", worker_id="worker")
    with pytest.raises(ContinuationLeaseLostError):
        await dispatcher._monitor(task, SimpleNamespace(resource_id="slot"), asyncio.Event())
    started, record = caplog.records
    assert started.message == "agent_task_resource_monitor_started"
    assert record.monitor_operation == "resource_renew" and record.operation_seconds == .25
    assert record.resource_lease_seconds == 3
    assert record.last_interrupt_poll_seconds == 4
    assert record.since_resource_renew_seconds == 4.25
    assert record.monitor_seconds == 4.5


@pytest.mark.asyncio
@pytest.mark.parametrize("wait_seconds,renew_seconds", [(1.25, .05), (.1, 1.25)])
async def test_monitor_failure_records_delay_before_resource_renew(monkeypatch, caplog, wait_seconds, renew_seconds):
    import src.application.orchestration.agent_task_dispatcher as module

    clock = iter([0.0, 0.0, wait_seconds, wait_seconds + renew_seconds])
    monkeypatch.setattr(module, "perf_counter", lambda: next(clock))

    async def delayed_wait(awaitable, timeout):
        awaitable.close()
        raise TimeoutError

    monkeypatch.setattr(module.asyncio, "wait_for", delayed_wait)

    async def renew(lease, *, lease_seconds):
        return False

    settings = SimpleNamespace(orchestration=SimpleNamespace(
        resource_default_lease_seconds=3, agent_task_control_poll_seconds=.1))
    dispatcher = AgentTaskDispatcher(settings, None, None, SimpleNamespace(renew=renew))
    task = SimpleNamespace(id="task", attempt_id="attempt", worker_id="worker")
    with pytest.raises(ContinuationLeaseLostError):
        await dispatcher._monitor(task, SimpleNamespace(resource_id="slot"), asyncio.Event())

    started, record = caplog.records
    assert started.message == "agent_task_resource_monitor_started"
    assert record.getMessage() == "agent_task_resource_renew_failed"
    assert record.resource_renew_wait_seconds == wait_seconds
    assert record.resource_renew_interval_seconds == .1
    assert record.operation_seconds == pytest.approx(renew_seconds)


def test_monitor_formatter_preserves_resource_wait_without_private_values():
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    record = logging.LogRecord("test", logging.WARNING, __file__, 1, "agent_task_resource_renew_failed", (), None)
    record.resource_renew_wait_seconds = 1.25
    record.resource_renew_interval_seconds = .1
    record.lease_redis_time_ms = 1_795_552_201_234
    record.lease_pttl_before_ms = -2
    record.lease_pttl_after_ms = -2
    record.owner_token = "fixture-private-owner"
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {
        "resource_renew_wait_seconds": 1.25, "resource_renew_interval_seconds": .1,
        "lease_redis_time_ms": 1_795_552_201_234, "lease_pttl_before_ms": -2, "lease_pttl_after_ms": -2,
    }
    assert "fixture-private-owner" not in rendered


def test_diagnostic_formatter_never_formats_non_scalar_values():
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    class PrivateValue:
        def __str__(self):
            raise AssertionError("must not inspect a private value")

        __repr__ = __str__

    record = logging.LogRecord("test", logging.WARNING, __file__, 1, "controlled_event", (), None)
    record.error_type = PrivateValue()
    record.payload = PrivateValue()
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {"error_type": "<unsupported>"}


def test_diagnostic_formatter_preserves_scalar_settlement_lineage_without_private_values():
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    class PrivateValue:
        def __str__(self):
            raise AssertionError("must not inspect a private value")

        __repr__ = __str__

    record = logging.LogRecord("test", logging.INFO, __file__, 1, "agent_case_settlement_admission_observed", (), None)
    record.task_id = "original-task"
    record.successor_task_id = "settlement-task"
    record.successor_status = "queued"
    record.automatic_replay = False
    record.payload = PrivateValue()
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    expected = {"task_id": "original-task", "successor_task_id": "settlement-task",
        "successor_status": "queued", "automatic_replay": False}
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == expected
    record.successor_task_id = PrivateValue()
    record.successor_status = PrivateValue()
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {**expected,
        "successor_task_id": "<unsupported>", "successor_status": "<unsupported>"}


def test_diagnostic_formatter_preserves_interrupted_model_call_lineage():
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    record = logging.LogRecord(
        "test", logging.WARNING, __file__, 1,
        "framework_model_invocations_classified_unknown_on_interrupt", (), None,
    )
    expected = {
        "inflight_model_call_count": 2,
        "attempt_count": 2,
        "outcome_code": "execution_interrupted",
        "owner_task_id": "graph-task-17",
        "owner_attempt_id": "attempt-3",
    }
    for name, value in expected.items():
        setattr(record, name, value)
    ContextFilter().filter(record)

    rendered = ContextFormatter(LOG_FORMAT).format(record)

    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("alive,exitcode", [(True, None), (False, 3)])
async def test_worker_gate_timeout_keeps_exception_and_reports_only_process_state(alive, exitcode):
    from tests.test_framework_task_control import wait_gate

    failure = TimeoutError("original Redis wait failure")

    async def blpop(key, *, timeout):
        raise failure

    process = SimpleNamespace(pid=123, exitcode=exitcode, is_alive=lambda: alive)
    with pytest.raises(TimeoutError) as captured:
        await wait_gate(SimpleNamespace(blpop=blpop), "private-gate-key", 20, process=process)
    assert captured.value is failure
    assert captured.value.__notes__ == [
        f"Worker gate timed out after 20s: pid=123, alive={alive}, exitcode={exitcode}"]
    assert "private" not in str(captured.value.__notes__)


@pytest.mark.asyncio
async def test_worker_gate_deadline_is_not_extended_by_diagnostics():
    from tests.test_framework_task_control import wait_gate

    cancelled = asyncio.Event()

    async def blpop(key, *, timeout):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    process = SimpleNamespace(pid=123, exitcode=None, is_alive=lambda: True)
    with pytest.raises(TimeoutError) as captured:
        await wait_gate(SimpleNamespace(blpop=blpop), "private-gate-key", .001, process=process)
    assert cancelled.is_set()
    assert captured.value.__notes__ == [
        "Worker gate timed out after 0.001s: pid=123, alive=True, exitcode=None"]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["owner_refresh", "interrupt_poll"])
async def test_blocked_database_control_cannot_starve_independent_resource_heartbeat(operation):
    entered, release, refreshed, cancelled = (asyncio.Event() for _ in range(4))
    renewals = 0
    async def renew_resource(*args, **kwargs):
        nonlocal renewals
        renewals += 1
        if renewals >= 4:
            refreshed.set()
        return True
    async def blocked_control(*args):
        entered.set()
        try:
            await release.wait()
            return False
        finally:
            cancelled.set()
    settings = SimpleNamespace(orchestration=SimpleNamespace(resource_default_lease_seconds=2,
        turn_execution_lease_seconds=120, agent_task_control_poll_seconds=.001))
    dispatcher = AgentTaskDispatcher(settings, SimpleNamespace(interrupt_requested=blocked_control), None,
        SimpleNamespace(renew=renew_resource))
    task = SimpleNamespace(id="blocked-database-control", operation="case_settle",
        worker_id="worker", attempt_id="attempt")
    stop = asyncio.Event()
    monitor = asyncio.create_task(dispatcher._monitor(task, SimpleNamespace(resource_id="slot"), stop,
        **({"renew_owner": blocked_control} if operation == "owner_refresh" else {})))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        await asyncio.wait_for(refreshed.wait(), 5)
        assert renewals >= 4 and not cancelled.is_set()
    finally:
        stop.set()
        release.set()
        await asyncio.wait_for(monitor, 5)
    assert cancelled.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["resource", "owner"])
async def test_independent_monitor_cancellation_waits_for_both_local_coroutines(operation, caplog):
    entered, stopped = asyncio.Event(), asyncio.Event()
    async def block(*args, **kwargs):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
    async def renew_resource(*args, **kwargs):
        if operation == "resource":
            await block()
        return True
    settings = SimpleNamespace(orchestration=SimpleNamespace(resource_default_lease_seconds=2,
        turn_execution_lease_seconds=120, agent_task_control_poll_seconds=.001))
    dispatcher = AgentTaskDispatcher(settings, None, None, SimpleNamespace(renew=renew_resource))
    task = SimpleNamespace(id="scoped-cancellation", operation="case_settle", worker_id="worker", attempt_id="attempt")
    monitor = asyncio.create_task(dispatcher._monitor(task, SimpleNamespace(resource_id="slot"),
        asyncio.Event(), renew_owner=block))
    try:
        await asyncio.wait_for(entered.wait(), 5)
        monitor.cancel()
        with pytest.raises(asyncio.CancelledError):
            await monitor
        assert stopped.is_set()
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
    assert caplog.messages == ["agent_task_resource_monitor_started"]


@pytest.mark.asyncio
async def test_owner_refresh_noncontention_error_is_not_swallowed_or_retried(caplog):
    private = "fixture-private-owner-diagnostic-input"
    original = RuntimeError(private)
    calls = []
    async def renew_resource(*args, **kwargs):
        return True
    async def fail():
        calls.append(True)
        raise original
    settings = SimpleNamespace(orchestration=SimpleNamespace(resource_default_lease_seconds=2,
        turn_execution_lease_seconds=120, agent_task_control_poll_seconds=.001))
    dispatcher = AgentTaskDispatcher(settings, None, None, SimpleNamespace(renew=renew_resource))
    task = SimpleNamespace(id="owner-rejected", operation="case_settle", attempt_id="attempt", worker_id="worker")
    with pytest.raises(RuntimeError) as raised:
        await dispatcher._monitor(task, SimpleNamespace(resource_id="slot"), asyncio.Event(), renew_owner=fail)
    assert raised.value is original and calls == [True]
    started, record = caplog.records
    assert started.message == "agent_task_resource_monitor_started"
    assert record.message == "agent_case_settlement_renew_failed" and record.monitor_operation == "settlement_renew"
    assert private not in repr(record.__dict__)


@pytest.mark.asyncio
async def test_initial_owner_refresh_runs_immediately_after_admission_resource_renewal():
    calls = []
    refreshed = asyncio.Event()
    stop = asyncio.Event()

    async def renew_resource(*args, **kwargs):
        calls.append("resource")
        return True

    async def renew_owner():
        calls.append("owner")
        refreshed.set()
        stop.set()
        return True

    settings = SimpleNamespace(orchestration=SimpleNamespace(resource_default_lease_seconds=120,
        turn_execution_lease_seconds=120, agent_task_control_poll_seconds=60))
    dispatcher = AgentTaskDispatcher(settings, None, None, SimpleNamespace(renew=renew_resource))
    lease = SimpleNamespace(resource_id="admitted-slot")
    task = SimpleNamespace(id="initial-owner-refresh", operation="case_settle", attempt_id="attempt",
        worker_id="worker")

    assert await dispatcher._resources.renew(lease, lease_seconds=120)
    monitor = asyncio.create_task(dispatcher._monitor(task, lease, stop, renew_owner=renew_owner))
    try:
        await asyncio.wait_for(refreshed.wait(), 1)
        await asyncio.wait_for(monitor, 1)
    finally:
        stop.set()
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)

    assert calls == ["resource", "owner"]


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type,event,level", [
    (TaskDeferred, "agent_task_monitor_deferred", logging.INFO),
    (RuntimeError, "agent_task_monitor_wait_failed", logging.ERROR),
])
async def test_original_admission_outcome_keeps_its_semantics_in_monitor(caplog, error_type, event, level):
    # Captured H03: A's owner claim defers while sibling B is still running.
    # The same admission future is awaited by dispatch and its control monitor.
    failure = error_type("Formal approval continuation already owned or requires reconciliation")
    admission = asyncio.get_running_loop().create_future()
    admission.set_exception(failure)
    calls = []

    async def unexpected(*args, **kwargs):
        calls.append(True)
        pytest.fail("A rejected admission cannot renew or poll its execution owner")

    settings = SimpleNamespace(orchestration=SimpleNamespace(resource_default_lease_seconds=20,
        turn_execution_lease_seconds=20, agent_task_control_poll_seconds=1))
    task = SimpleNamespace(id="original-A", attempt_id=None, worker_id=None, operation="case_approval")
    dispatcher = AgentTaskDispatcher(settings, None, None, SimpleNamespace(renew=unexpected))
    with pytest.raises(error_type) as raised:
        await dispatcher._monitor(task, SimpleNamespace(resource_id="original-A-slot"), asyncio.Event(),
            renew_owner=unexpected, owner_task=admission)
    assert raised.value is failure and admission.exception() is failure and calls == []
    started, record = caplog.records
    assert started.message == "agent_task_resource_monitor_started"
    assert record.message == event and record.levelno == level
    assert record.task_id == task.id and record.error_type == error_type.__name__
    assert record.monitor_operation == "wait"
    assert record.exc_info is None and str(failure) not in repr(record.__dict__)
