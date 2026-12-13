from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from contextlib import asynccontextmanager
from typing import get_args

import pytest

from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.infrastructure.redis_task_queue import QueuedTask
from src.schemas.agent_task import AgentTaskCommandV2
from src.schemas.framework_message_stage import FrameworkMessageRecoveryLink, FrameworkMessageStage
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.session import ChatMessage, MessageRole, SendMessageRequest
from tests.test_agent_task_dispatch import harness
from tests.test_framework_model_admission import admission
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred


def binding(*, session_id: str = "session-1", turn_id: str = "turn-1", **changes):
    value = {
        "binding_id": "binding-1",
        "session_id": session_id,
        "turn_id": turn_id,
        "runtime_kind": "deepagents",
        "runtime_version": "v2.0.0",
        "state_schema_version": 2,
        "thread_id": turn_id,
        "checkpoint_namespace": "qa:v2",
        "prompt_version": "prompt-1",
        "skill_version": "skill-1",
        "tool_schema_version": "tools-1",
        "model_config_fingerprint": "model-1",
        "dependency_lock_sha256": "a" * 64,
    }
    value.update(changes)
    return RuntimeBinding(**value)


def command(runtime_binding: RuntimeBinding) -> AgentTaskCommandV2:
    return AgentTaskCommandV2(
        task_id="task-1",
        session_id=runtime_binding.session_id,
        turn_id=runtime_binding.turn_id,
        request_id="request-1",
        trace_id="trace-1",
        runtime_binding=runtime_binding,
    )


class _Settings:
    class orchestration:
        agent_task_stream = "qa:tasks:agent"
        agent_task_v2_stream = "qa:tasks:agent:v2"


class _Tasks:
    def __init__(self, stored):
        self.stored = stored
        self.claimed = []
        self.message_recoveries = []
        self.framework_capabilities = []
        self.model_ledger_checks = []
        self.binding_readers = []

    async def get(self, task_id, *, framework_capabilities=None):
        assert task_id == self.stored.id
        self.binding_readers.append(framework_capabilities)
        return self.stored

    async def get_framework_message_stage_version(self, task_id, *, session_id):
        assert task_id == self.stored.id and session_id == self.stored.session_id
        return None

    async def claim(self, task_id, *, worker_id, expected_binding=None, framework_capabilities=None, check_model_ledger=False):
        assert task_id == self.stored.id
        assert expected_binding == self.stored.runtime_binding
        self.claimed.append(worker_id)
        self.framework_capabilities.append(framework_capabilities)
        self.model_ledger_checks.append(check_model_ledger)
        return self.stored

    async def ensure_framework_message_recovery(self, task_id, *, native_reader=None):
        assert task_id == self.stored.id
        self.message_recoveries.append((task_id, native_reader))
        return None

    async def ensure_framework_reconciliation(self, task_id):
        assert task_id == self.stored.id
        return None


def stored_task(runtime_binding):
    return SimpleNamespace(
        id="task-1",
        operation="message",
        session_id=runtime_binding.session_id,
        turn_id=runtime_binding.turn_id,
        project_id=None,
        request_id="request-1",
        trace_id="trace-1",
        run_id=None,
        run_item_id=None,
        reference_id=None,
        runtime_binding=runtime_binding,
        runtime_owner=None,
        status="claimed",
        created_at=datetime.now(timezone.utc),
        attempt_no=1,
        attempt_id="attempt-1",
        worker_id="v2-worker",
    )


def test_recovery_link_serializer_preserves_legacy_and_explicit_digest_versions():
    identity = dict(task_id="next", predecessor_task_id="previous", predecessor_attempt_id="attempt",
        predecessor_owner_epoch=1, budget_sha256="budget", admitted_at=datetime.now(timezone.utc),
        resume_phase="native_continuing", pending_sha256="a" * 64, native_pending_proof={"proof": True})
    legacy = FrameworkMessageRecoveryLink(**identity)
    assert "pending_sha256_version" not in legacy.model_dump(mode="json")

    current = FrameworkMessageRecoveryLink(**identity, pending_sha256_version=2)
    assert current.model_dump(mode="json")["pending_sha256_version"] == 2
    next_format = FrameworkMessageRecoveryLink(**identity, pending_sha256_version=3)
    assert next_format.model_dump(mode="json")["pending_sha256_version"] == 3


@pytest.mark.asyncio
async def test_legacy_dispatcher_rejects_v2_before_task_lookup():
    runtime_binding = binding()
    tasks = _Tasks(stored_task(runtime_binding))
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None)
    delivery = QueuedTask("message-1", command(runtime_binding).model_dump(mode="json"))

    with pytest.raises(ValueError, match="v2 agent command requires the v2 worker stream"):
        await dispatcher.handle(delivery, worker_id="legacy-worker")

    assert tasks.claimed == []


@pytest.mark.asyncio
async def test_v2_dispatcher_requires_persisted_binding_and_executes_once():
    runtime_binding = binding()
    task = stored_task(runtime_binding)
    tasks = _Tasks(task)
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None,
        framework_capabilities=FrameworkWorkerCapabilities("a" * 64, True))
    executions = []

    async def execute(received):
        executions.append((received.id, received.runtime_binding))

    dispatcher._execute = execute
    delivery = QueuedTask("message-1", command(runtime_binding).model_dump(mode="json"))

    await dispatcher.handle_v2(delivery, worker_id="v2-worker")

    assert tasks.claimed == ["v2-worker"]
    assert tasks.binding_readers == tasks.framework_capabilities
    assert executions == [("task-1", runtime_binding)]


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["message", "message_recover", "approval_resume", "approval_recover", "framework_reconcile"])
async def test_unconfigured_v2_worker_defers_before_any_durable_binding_lookup(operation, caplog):
    selected = binding()
    tasks = _Tasks(stored_task(selected))
    tasks.stored.operation = operation
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None)
    wire = command(selected).model_dump(mode="json")
    wire["operation"] = operation

    with pytest.raises(TaskDeferred, match="framework_worker_capabilities_unavailable"):
        await dispatcher.handle_v2(QueuedTask("unconfigured-reader", wire), worker_id="unconfigured-worker")

    assert tasks.binding_readers == [] and tasks.claimed == []
    records = [row for row in caplog.records if row.message == "agent_v2_capability_unavailable"]
    assert len(records) == 1 and records[0].reason == "framework_worker_capabilities_unavailable"
    assert records[0].task_id == "task-1" and records[0].exc_info is None


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["lookup", "stage_version"])
async def test_one_delivery_keeps_its_captured_capabilities_across_awaited_reads(window, monkeypatch):
    selected = binding()
    tasks = _Tasks(stored_task(selected))
    captured = FrameworkWorkerCapabilities("a" * 64, True)
    replacement = FrameworkWorkerCapabilities("a" * 64, False)
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None, framework_capabilities=captured)
    method = "get" if window == "lookup" else "get_framework_message_stage_version"
    original = getattr(tasks, method)

    async def replace_after_read(*args, **kwargs):
        result = await original(*args, **kwargs)
        dispatcher.set_framework_capabilities(replacement)
        return result

    monkeypatch.setattr(tasks, method, replace_after_read)
    executions = []

    async def execute(task):
        executions.append(task.id)

    dispatcher._execute = execute
    delivery = QueuedTask("captured-reader", command(selected).model_dump(mode="json"))
    await dispatcher.handle_v2(delivery, worker_id="captured-worker")
    assert tasks.binding_readers == [captured] and tasks.framework_capabilities == [captured]
    assert executions == ["task-1"] and dispatcher._framework_capabilities is replacement
    with pytest.raises(TaskDeferred, match="framework_deepagents_unavailable"):
        await dispatcher.handle_v2(delivery, worker_id="next-worker")
    assert tasks.binding_readers == [captured, replacement]
    assert tasks.claimed == ["captured-worker"] and executions == ["task-1"]


@pytest.mark.asyncio
async def test_legacy_lookup_deferral_is_not_reclassified_as_a_framework_binding_wait(monkeypatch, caplog):
    selected = binding()
    tasks = _Tasks(stored_task(selected))
    tasks.stored.runtime_binding = None

    async def defer(task_id):
        raise TaskDeferred("controlled legacy lookup deferral")

    monkeypatch.setattr(tasks, "get", defer)
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None)
    wire = command(selected).model_dump(mode="json", exclude={"runtime_binding"})
    wire["schema_version"] = 1
    with pytest.raises(TaskDeferred, match="controlled legacy lookup deferral"):
        await dispatcher.handle(QueuedTask("legacy-read", wire), worker_id="legacy-reader")
    assert tasks.claimed == []
    assert not any(row.message == "agent_v2_binding_reader_unavailable" for row in caplog.records)


@pytest.mark.parametrize("changes", [
    {"future_field": "private-binding-input"}, {"runtime_kind": "future-runtime"},
    {"model_transport": "future-transport"},
    {"release_reference": {"schema_version": 2, "archive_sha256": "b" * 64,
        "size_bytes": 1234, "source_revision": "c" * 40}},
])
def test_persisted_binding_reader_defers_only_unsupported_declared_formats(changes):
    raw = {**binding().model_dump(mode="json"), **changes}
    with pytest.raises(TaskDeferred, match="framework_binding_format_unavailable") as caught:
        FrameworkWorkerCapabilities.require_binding_format(raw)
    assert caught.value.__suppress_context__ and "private-binding-input" not in str(caught.value)


@pytest.mark.parametrize("changes", [{"dependency_lock_sha256": "broken"}, {"thread_id": "other-turn"},
    {"fingerprint": "0" * 64}, {"prompt_version": ""}])
def test_persisted_binding_known_validation_errors_do_not_become_compatibility_waits(changes):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        FrameworkWorkerCapabilities.require_binding_format({**binding().model_dump(mode="json"), **changes})


def test_persisted_binding_reader_retains_compatible_historical_wire_and_model():
    original = binding()
    wire = original.model_dump(mode="json")
    assert FrameworkWorkerCapabilities.require_binding_format(wire) == original
    assert FrameworkWorkerCapabilities.require_binding_format(original) == original
    assert wire == original.model_dump(mode="json") and "release_reference" not in wire


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["message", "message_recover", "approval_resume", "approval_recover", "framework_reconcile"])
async def test_model_reader_capabilities_reach_claim_for_all_bound_operations(operation):
    selected = binding()
    task = stored_task(selected)
    task.operation = operation
    task.reference_id = "approval-1" if operation != "message" else None
    tasks = _Tasks(task)
    caps = FrameworkWorkerCapabilities("a" * 64, True)
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None,
        framework_capabilities=caps, framework_model_calls=object())
    executions = []

    async def execute(received):
        executions.append(received.id)

    dispatcher._execute = execute
    envelope = command(selected).model_copy(update={"operation": operation, "reference_id": task.reference_id})
    await dispatcher.handle_v2(QueuedTask("reader-admission", envelope.model_dump(mode="json")), worker_id="v2-worker")
    assert tasks.claimed == ["v2-worker"] and executions == [task.id]
    assert tasks.framework_capabilities == [caps] and tasks.model_ledger_checks == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["claimed", "recovery_required"])
@pytest.mark.parametrize("native_reader", [None, object()])
async def test_v2_dispatcher_forwards_native_reader_at_existing_recovery_entries(status, native_reader):
    selected = binding()
    task = stored_task(selected)
    task.status = status
    tasks = _Tasks(task)
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None,
        framework_capabilities=FrameworkWorkerCapabilities("a" * 64, True),
        framework_native_reader=native_reader)
    executions = []

    async def execute(received):
        executions.append(received.id)

    dispatcher._execute = execute
    delivery = QueuedTask("message-1", command(selected).model_dump(mode="json"))
    await dispatcher.handle_v2(delivery, worker_id="v2-worker")

    assert tasks.message_recoveries == [(task.id, native_reader)]
    assert executions == ([task.id] if status == "claimed" else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["message", "message_recover", "approval_resume", "approval_recover", "framework_reconcile"])
@pytest.mark.parametrize("reader,format_version", [(reader, version)
    for reader in range(15, FrameworkWorkerCapabilities("a" * 64, True).message_stage_max_version + 1)
    for version in (reader, reader + 1)])
async def test_approval_preparation_format_is_checked_before_claim(operation, reader, format_version):
    selected = binding()
    task = stored_task(selected)
    task.operation = operation
    task.reference_id = "approval-1" if operation != "message" else None
    tasks = _Tasks(task)

    async def version(task_id, *, session_id):
        assert task_id == task.id and session_id == task.session_id
        return format_version

    tasks.get_framework_message_stage_version = version
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None,
        framework_capabilities=FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=reader))
    executions = []

    async def execute(received):
        executions.append(received.id)

    dispatcher._execute = execute
    envelope = command(selected).model_copy(update={"operation": operation, "reference_id": task.reference_id})
    delivery = QueuedTask("message-1", envelope.model_dump(mode="json"))
    if format_version > reader:
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            await dispatcher.handle_v2(delivery, worker_id="v2-worker")
        assert tasks.claimed == executions == []
    else:
        await dispatcher.handle_v2(delivery, worker_id="v2-worker")
        assert tasks.claimed == ["v2-worker"] and executions == [task.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage_version,reader_version", [(48, 47), (49, 48), (50, 49)])
async def test_native_continuation_is_deferred_by_previous_worker_before_claim(stage_version, reader_version):
    selected = binding()
    task = stored_task(selected)
    task.operation = "message_recover"
    task.reference_id = "origin-task"
    tasks = _Tasks(task)

    async def version(task_id, *, session_id):
        assert task_id == task.id and session_id == task.session_id
        return stage_version

    tasks.get_framework_message_stage_version = version
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None,
        framework_capabilities=FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=reader_version))
    envelope = command(selected).model_copy(update={"operation": "message_recover", "reference_id": task.reference_id})
    delivery = QueuedTask("message-1", envelope.model_dump(mode="json"))

    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        await dispatcher.handle_v2(delivery, worker_id="legacy-v47-worker")

    assert tasks.claimed == []


@pytest.mark.asyncio
async def test_v2_dispatcher_rejects_binding_drift_before_claim():
    command_binding = binding()
    stored_binding = binding(runtime_version="langgraph-1.2")
    tasks = _Tasks(stored_task(stored_binding))
    capabilities = FrameworkWorkerCapabilities("a" * 64, True)
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None, framework_capabilities=capabilities)
    delivery = QueuedTask("message-1", command(command_binding).model_dump(mode="json"))

    with pytest.raises(ValueError, match="runtime binding"):
        await dispatcher.handle_v2(delivery, worker_id="v2-worker")

    assert tasks.binding_readers == [capabilities] and tasks.claimed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["unconfigured", "flags", "configuration"])
async def test_v2_worker_entrypoint_uses_only_v2_stream_and_dispatcher(monkeypatch, tmp_path, source):
    from src.cli import run_agent_v2_worker as module
    from src.core.config import DeepAgentsConfig
    from src.schemas.framework_release import FrameworkReleaseReference
    import json

    pinned = source != "unconfigured"
    runtime_binding = binding()
    wire = command(runtime_binding).model_dump(mode="json")
    received = []
    reference = FrameworkReleaseReference(archive_sha256="b" * 64, size_bytes=1234, source_revision="c" * 40)
    reference_path = tmp_path / "release.json"
    reference_path.write_text(reference.model_dump_json(), encoding="utf-8")
    checked = []

    def installed(store, value, *, deepagents_available):
        assert store == tmp_path and value == json.loads(reference_path.read_text(encoding="utf-8"))
        checked.append(True)
        return FrameworkWorkerCapabilities("a" * 64, deepagents_available, release_reference=reference)

    monkeypatch.setattr(FrameworkWorkerCapabilities, "from_release", installed)

    class Dispatcher:
        def set_framework_capabilities(self, capabilities):
            assert capabilities.deepagents_available
            assert capabilities.release_reference == (reference if pinned else None)

        async def handle_v2(self, task, *, worker_id):
            received.append((task.payload, worker_id))

    class Queue:
        instances = []

        def __init__(self, _url, **kwargs):
            self.stream = kwargs["stream"]
            self.group = kwargs["group"]
            Queue.instances.append(self)

        async def connect(self):
            pass

        async def close(self):
            pass

    class Worker:
        last = None

        def __init__(self, handler):
            self.handler = handler
            Worker.last = self

        @classmethod
        def from_settings(cls, queue, *, settings, consumer, handler):
            assert queue.stream == settings.orchestration.agent_task_v2_stream
            assert consumer == "v2-test-worker"
            return cls(handler)

        async def run_once(self):
            await self.handler(
                QueuedTask(
                    "message-1",
                    wire,
                )
            )

        def stop(self):
            pass

        async def run(self):
            await self.run_once()

    @asynccontextmanager
    async def lifespan(_app):
        yield

    settings = SimpleNamespace(
        database=SimpleNamespace(redis_url="redis://unused"),
        deep_agents=DeepAgentsConfig(enabled=True, checkpoint_enabled=True,
            release_store=tmp_path if source == "configuration" else None,
            release_reference=reference_path if source == "configuration" else None),
        orchestration=SimpleNamespace(
            agent_task_v2_stream="qa:tasks:agent:v2",
            agent_task_v2_consumer_group="qa:workers:agent-v2",
            redis_task_socket_timeout_seconds=1,
            redis_task_retention_seconds=60,
            redis_task_retention_interval_seconds=1,
            redis_task_retention_batch_size=10,
        ),
    )
    fake_app = SimpleNamespace(
        state=SimpleNamespace(agent_task_dispatcher=Dispatcher()),
        router=SimpleNamespace(lifespan_context=lifespan),
    )
    monkeypatch.setattr(module, "get_settings", lambda: settings)
    monkeypatch.setattr(module, "app", fake_app)
    monkeypatch.setattr(module, "RedisTaskQueue", Queue)
    monkeypatch.setattr(module, "RedisTaskWorker", Worker)

    await module._run(once=True, worker_id="v2-test-worker", release_store=tmp_path if source == "flags" else None,
        release_reference=reference_path if source == "flags" else None)

    assert [(queue.stream, queue.group) for queue in Queue.instances] == [
        ("qa:tasks:agent:v2", "qa:workers:agent-v2")
    ]
    assert received == [(wire, "v2-test-worker")]
    assert checked == ([True] if pinned else [])


@pytest.mark.asyncio
async def test_v2_worker_executes_persisted_task_with_binding_context(admission):
    """Real PG/outbox/Redis/dispatcher/SessionService; controlled runtime response."""
    from uuid import uuid4

    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.redis_task_worker import RedisTaskWorker

    harness = admission
    runtime_binding = binding(
        session_id=harness.session_id,
        turn_id=f"turn-{uuid4().hex}",
        binding_id=f"binding-{uuid4().hex}",
    )
    harness.settings.orchestration.agent_task_v2_stream = f"{harness.prefix}:tasks:agent:v2"
    harness.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities("a" * 64, True))
    task_command = AgentTaskCommandV2(
        task_id=f"task-{uuid4().hex}",
        session_id=harness.session_id,
        turn_id=runtime_binding.turn_id,
        request_id=f"request-{uuid4().hex}",
        trace_id=f"trace-{uuid4().hex}",
        runtime_binding=runtime_binding,
    )
    payload = SendMessageRequest(
        content="execute through the v2 worker",
        submit_mode="background",
        metadata={"client_message_id": f"client-{uuid4().hex}"},
    )
    message = ChatMessage(
        id=f"message-{uuid4().hex}",
        role=MessageRole.user,
        content=payload.content,
        created_at=datetime.now(timezone.utc),
        metadata={"turn_id": runtime_binding.turn_id, "context_eligible": False},
    )
    task = await harness.tasks.submit_v2(
        task_command,
        payload,
        message,
        idempotency_key=f"client-{uuid4().hex}",
        model_budget=harness.budget.model_copy(update={"model_config_fingerprints": {
            "primary": runtime_binding.model_config_fingerprint}}),
    )
    with pytest.raises(ValueError, match="claim runtime binding"):
        await harness.tasks.claim(task.id, worker_id="legacy-cannot-claim")
    with pytest.raises(ValueError, match="claim runtime binding"):
        await harness.tasks.claim(task.id, worker_id="wrong-artifact", expected_binding=binding(
            session_id=harness.session_id, turn_id=runtime_binding.turn_id,
            runtime_version="future-version"))
    assert (await harness.tasks.get(task.id)).attempt_no == 0

    v2_queue = RedisTaskQueue(
        harness.settings.database.redis_url,
        stream=harness.settings.orchestration.agent_task_v2_stream,
        group=f"v2-test-{uuid4().hex}",
        client=harness.redis,
    )
    await v2_queue.connect()
    contexts = []
    bindings = []
    errors = []
    original_execute = harness.runtime.execute_turn

    async def tracked_execute(session, request, **kwargs):
        from src.runtime.execution_context import current_framework_owner

        captured = current_framework_owner()
        assert captured is not None and captured.binding == request.runtime_binding
        contexts.append(dict(request.context))
        bindings.append(request.runtime_binding)
        return await original_execute(session, request, **kwargs)

    harness.runtime.execute_turn = tracked_execute
    async def handle(item):
        try:
            await harness.dispatcher.handle_v2(item, worker_id="v2-live-worker")
        except Exception as exc:
            errors.append(exc)
            raise
    try:
        assert await harness.outbox.relay_once(
            queue_for_stream=lambda stream: v2_queue
            if stream == harness.settings.orchestration.agent_task_v2_stream
            else None,
        ) == 1
        worker = RedisTaskWorker(
            v2_queue,
            consumer="v2-live-worker",
            handler=handle,
            block_ms=0,
        )
        processed = await worker.run_once()
        if errors:
            raise errors[0]
        assert processed == 1
        completed = await harness.tasks.get(task.id)
        assert completed.status == "completed"
        assert completed.runtime_binding == runtime_binding
        assert contexts
        assert bindings == [runtime_binding]
        await harness.dispatcher.handle_v2(
            QueuedTask("duplicate", task_command.model_dump(mode="json")),
            worker_id="duplicate-worker",
        )
        assert bindings == [runtime_binding]
        assert (await harness.tasks.get(task.id)).attempt_no == 1
        assert not await v2_queue.pending()
    finally:
        await harness.redis.delete(v2_queue.stream, f"{v2_queue.stream}:dead_letter")


@pytest.mark.asyncio
@pytest.mark.parametrize("changes,available,reason", [
    ({"runtime_version": "future-version"}, True, "runtime_version"),
    ({"state_schema_version": 3}, True, "state_schema"),
    ({"dependency_lock_sha256": "b" * 64}, True, "dependency_artifact"),
    ({"runtime_kind": "langgraph"}, True, "runtime_kind"),
    ({}, False, "deepagents"),
])
async def test_unavailable_runtime_is_deferred_without_claim(changes, available, reason):
    selected = binding(**changes)
    tasks = _Tasks(stored_task(selected))
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None,
        framework_capabilities=FrameworkWorkerCapabilities("a" * 64, available))
    with pytest.raises(TaskDeferred, match=reason):
        await dispatcher.handle_v2(
            QueuedTask("message-1", command(selected).model_dump(mode="json")),
            worker_id="incompatible-worker",
        )
    assert tasks.claimed == []


@pytest.mark.asyncio
async def test_legacy_wire_cannot_claim_bound_v2_record():
    selected = binding()
    tasks = _Tasks(stored_task(selected))
    wire = command(selected).model_dump(mode="json", exclude={"runtime_binding"})
    wire["schema_version"] = 1
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None)
    with pytest.raises(ValueError, match="requires a v2"):
        await dispatcher.handle(QueuedTask("forged-wire", wire), worker_id="legacy-worker")
    assert tasks.claimed == []


@pytest.mark.parametrize("operation", ["coordinator_child", "coordinator_resume"])
def test_unimplemented_framework_operations_remain_unavailable(operation):
    with pytest.raises(TaskDeferred, match="framework_operation_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True).require(binding(), operation=operation)


def test_manual_resume_framework_capability_is_available_for_pause_settlement():
    FrameworkWorkerCapabilities("a" * 64, True).require(binding(), operation="manual_resume")


def test_binding_controls_runtime_and_checkpoint_namespace():
    from src.application.runtime.runtime_service import RuntimeService
    from src.runtime.control import RuntimeControlRegistry
    from src.registry.tools import ToolRegistry
    from tests.test_deep_agent_runtime_adapter import _ModelRuntimeStub, _runtime_session, _runtime_request

    runtime = RuntimeService(graph=None, model_runtime_service=_ModelRuntimeStub(),
        tool_runtime_service=object(), tool_registry=ToolRegistry(),
        runtime_control=RuntimeControlRegistry(), deep_agent_enabled=True,
        deep_agent_runtime_adapter=object(), deep_agent_pilot_mode_keys=["other-mode"])
    request = _runtime_request("session-1", "turn-1")
    assert not runtime._should_use_deep_agent(request)
    request.runtime_binding = binding()
    # Existing turns use their binding, independently of the route for new turns.
    assert runtime._should_use_deep_agent(request)
    state = runtime._build_initial_state(_runtime_session("session-1"), request)
    assert state["context_bundle"]["runtime_binding"] == request.runtime_binding.model_dump(mode="json")
    assert state["context_bundle"]["checkpoint_namespace"] == "qa:v2"
    request.runtime_binding = binding(runtime_kind="langgraph")
    with pytest.raises(ValueError, match="no implemented v2"):
        runtime._should_use_deep_agent(request)


def test_public_input_cannot_supply_runtime_binding_or_namespace():
    from src.application.orchestration.input_orchestrator_service import InputOrchestratorService
    from src.registry.modes import ModeRegistry
    from tests.test_deep_agent_runtime_adapter import _runtime_session

    request = InputOrchestratorService(ModeRegistry()).orchestrate(
        _runtime_session("session-1"), SendMessageRequest(content="review", context={
            "runtime_binding": binding().model_dump(mode="json"),
            "runtime_kind": "deepagents", "runtime_version": "future-version",
            "checkpoint_namespace": "other-thread",
        }))
    assert request.runtime_binding is None
    assert not {"runtime_binding", "runtime_kind", "runtime_version", "checkpoint_namespace"} & request.context.keys()


@pytest.mark.asyncio
async def test_bound_runtime_cannot_execute_without_a_captured_owner():
    from src.application.runtime.runtime_service import RuntimeService
    from src.runtime.control import RuntimeControlRegistry
    from src.registry.tools import ToolRegistry
    from tests.test_deep_agent_runtime_adapter import _ModelRuntimeStub, _runtime_session, _runtime_request

    runtime = RuntimeService(graph=None, model_runtime_service=_ModelRuntimeStub(),
        tool_runtime_service=object(), tool_registry=ToolRegistry(),
        runtime_control=RuntimeControlRegistry(), deep_agent_enabled=True,
        deep_agent_runtime_adapter=object())
    request = _runtime_request("session-1", "turn-1")
    request.runtime_binding = binding()
    with pytest.raises(RuntimeError, match="captured execution owner"):
        await runtime._execute_deep_agent_turn(_runtime_session("session-1"), request,
            state={}, pilot_stage="DA-E1", on_model_chunk=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
async def test_v2_expired_attempt_reuses_admission_only_before_execution(admission, started):
    from src.runtime.store import ContinuationLeaseLostError
    from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload
    from uuid import uuid4

    harness = admission
    selected = make_binding(harness.session_id, f"turn-{uuid4().hex}")
    task_command = make_command(harness, selected)
    task = await harness.tasks.submit_v2(task_command, make_payload(), make_message(harness, selected),
        idempotency_key=f"client-{uuid4().hex}", model_budget=harness.budget.model_copy(update={
            "model_config_fingerprints": {"primary": selected.model_config_fingerprint}}))
    owner = await harness.tasks.claim(task.id, worker_id="expired-worker", expected_binding=selected)
    if started:
        await harness.tasks.begin(owner, resource_id=f"turn:{task.id}", fencing_token=1)
    assert await harness.store.renew_turn_execution(harness.session_id, owner.lease_token, 0)
    harness.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities("a" * 64, True))
    await harness.dispatcher.handle_v2(
        QueuedTask("redelivery", task_command.model_dump(mode="json")), worker_id="replacement")
    current = await harness.tasks.get(task.id)
    assert current.status == ("recovery_required" if started else "completed")
    assert current.attempt_no == (1 if started else 2)
    assert len(harness.runtime.calls) == (0 if started else 1)
    with pytest.raises(ContinuationLeaseLostError):
        await harness.tasks.finish(owner, status="completed")


def stage_record(**changes):
    from src.schemas.framework_message_stage import FrameworkMessageStage

    now = datetime.now(timezone.utc)
    value = FrameworkMessageStage(task_id="task-1", binding_id="binding-1", input_sha256="input",
        user_message_id="message-1", phase="submitted", created_at=now, updated_at=now).model_dump(mode="json")
    value.update(changes)
    return value


STAGE_MATERIAL_KEYS = (
    "post_commit_memory_intent", "post_commit_memory_plan", "post_commit_memory_execution",
    "approval_graph_inputs", "pause_resume_graph_inputs", "graph_input_asset", "observation_projection_asset",
    "observation_projection_commits", "event_projection_commits", "snapshot_projection_commit",
    "runtime_result_asset", "paused_runtime_result_asset", "paused_projection_parts", "application_projection_commit", "semantic_input",
    "submission_source",
)


def test_stage_material_schema_inventory_uses_the_original_codec_catalogue():
    from pydantic import TypeAdapter
    from src.schemas.framework_message_stage import FrameworkSubmissionSource
    from src.runtime import framework_message_stages as module
    from src.schemas.framework_graph_input import (
        FrameworkApprovalGraphInput, FrameworkPauseResumeGraphInput, FrameworkGraphInputAsset, FrameworkPreparedGraphInputAsset,
    )
    from src.schemas.framework_runtime_result import FrameworkRuntimeResultAsset

    schemas = module.message_stage_material_schemas()
    assert set(schemas) == set(module.message_stage_material_readers()) == set(STAGE_MATERIAL_KEYS)
    assert schemas["runtime_result_asset"] == FrameworkRuntimeResultAsset.model_json_schema()
    assert schemas["submission_source"] == FrameworkSubmissionSource.model_json_schema()
    assert schemas["graph_input_asset"] == TypeAdapter(
        FrameworkGraphInputAsset | FrameworkPreparedGraphInputAsset).json_schema()
    assert schemas["approval_graph_inputs"] == TypeAdapter(dict[str, FrameworkApprovalGraphInput]).json_schema()
    assert schemas["pause_resume_graph_inputs"] == TypeAdapter(dict[str, FrameworkPauseResumeGraphInput]).json_schema()
    assert schemas["runtime_result_asset"]["additionalProperties"] is False
    assert schemas["runtime_result_asset"]["properties"]["schema_version"]["const"] == 1


def test_material_inventory_and_readers_follow_one_catalogue_without_granting_execution(monkeypatch):
    from src.runtime import framework_message_stages as module
    from src.schemas.semantic_input import PreparedSemanticInput

    seen = []
    reader = lambda value: seen.append(value)
    monkeypatch.setattr(module, "_message_stage_material_codecs", lambda: {
        "controlled_catalogue_entry": (reader, PreparedSemanticInput)})
    assert module.message_stage_material_readers() == {"controlled_catalogue_entry": reader}
    assert module.message_stage_material_schemas() == {
        "controlled_catalogue_entry": PreparedSemanticInput.model_json_schema()}
    assert not seen, "Generating a schema must not invoke material readers or execution ports"


@pytest.mark.parametrize("key", STAGE_MATERIAL_KEYS)
def test_each_material_schema_keeps_all_nested_definitions_readable(key):
    from src.runtime.framework_message_stages import message_stage_material_schemas

    schema = message_stage_material_schemas()[key]
    pending = [schema]
    while pending:
        node = pending.pop()
        if isinstance(node, dict):
            if "$ref" in node:
                assert node["$ref"].startswith("#/$defs/")
                assert node["$ref"].removeprefix("#/$defs/") in schema["$defs"]
            pending.extend(node.values())
        elif isinstance(node, list):
            pending.extend(node)


def test_material_catalogue_keeps_original_json_mode_memory_receipt_reading():
    from src.runtime.framework_message_stages import read_message_stage_material
    from tests.test_framework_turn_memory_reconciliation import _execution, _plan

    plan = _plan()
    original = _execution(plan, [item.request_id for item in plan.requests], state="completed")
    wire = original.model_dump(mode="json")
    assert read_message_stage_material("post_commit_memory_execution", wire) == original
    assert wire == original.model_dump(mode="json")
    value = stage_record(source_manifest={"post_commit_memory_execution": wire})
    assert FrameworkWorkerCapabilities("a" * 64, True).require_message_stage_format(value).source_manifest == value["source_manifest"]


@pytest.mark.parametrize("key", STAGE_MATERIAL_KEYS)
@pytest.mark.parametrize("new_field", [{"schema_version": 99}, {"future_field": "private-material-input"}])
def test_known_stage_materials_use_the_installed_strict_codecs(key, new_field):
    from src.runtime.framework_message_stages import message_stage_material_readers

    assert set(message_stage_material_readers()) == set(STAGE_MATERIAL_KEYS)
    material = {"invocation-task": new_field} if key in {"approval_graph_inputs", "pause_resume_graph_inputs"} else new_field
    # These are deliberately incomplete future formats. No valid asset or
    # recovery proof is implied by their presence in a manifest.
    value = stage_record(source_manifest={key: material})
    with pytest.raises(TaskDeferred, match="framework_message_stage_format_unavailable") as caught:
        FrameworkWorkerCapabilities("a" * 64, True).require_message_stage_format(value)
    assert caught.value.__suppress_context__ and "private-material-input" not in str(caught.value)


@pytest.mark.parametrize("version", get_args(FrameworkMessageStage.model_fields["schema_version"].annotation))
def test_stage_format_reader_retains_each_existing_version(version):
    from src.runtime.framework_message_stages import validate_message_stage

    value = stage_record(schema_version=version)
    capabilities = FrameworkWorkerCapabilities("a" * 64, True)
    if version > capabilities.message_stage_max_version:
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            capabilities.require_message_stage_format(value)
    else:
        compatible = capabilities.require_message_stage_format(value)
        assert compatible.schema_version == version and compatible.phase == value["phase"]
    assert validate_message_stage(value).schema_version == version


def test_paused_child_digest_stage61_is_deferred_by_workers_that_only_read_stage60():
    value = stage_record(schema_version=61)
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=60).require_message_stage_format(value)
    reader = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    assert reader.require_message_stage_format(value).schema_version == 61
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=61).require_message_stage(62)
    assert reader.require_message_stage_format(stage_record(schema_version=62)).schema_version == 62
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=62).require_message_stage(63)
    assert reader.require_message_stage_format(stage_record(schema_version=63)).schema_version == 63
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=63).require_message_stage(64)
    assert reader.require_message_stage_format(stage_record(schema_version=64)).schema_version == 64
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=64).require_message_stage(65)
    assert reader.require_message_stage_format(stage_record(schema_version=65)).schema_version == 65
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=65).require_message_stage(66)
    assert reader.require_message_stage_format(stage_record(schema_version=66)).schema_version == 66
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        reader.require_message_stage(67)


def test_stage61_paused_child_continuation_requires_source_proof_and_event_references():
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired, validate_message_stage
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_message_stage import FrameworkMessageRecoveryLink
    from src.application.deep_agents.native_pending import NativePendingProof
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from src.runtime.framework_event_completion import RuntimeEventReference
    from tests.test_runtime_binding_persistence import make_binding

    binding = make_binding("paused-stage-session", "paused-stage-turn")
    source = RuntimeCheckpointSource(binding=binding, owner_epoch=1, task_id="paused-origin",
        attempt_id="paused-attempt", worker_id="paused-worker")
    manifest = {"original_source": "fixed"}
    execution_request = {"original_request": "fixed"}
    proof = NativePendingProof(binding_fingerprint=binding.fingerprint, thread_id=binding.thread_id,
        checkpoint_id="paused-root-checkpoint", checkpoint_sha256="a" * 64,
        snapshot_sha256="b" * 64, pending_writes_sha256="c" * 64, next_nodes=("tools",),
        task_count=1, pending_write_count=0, serializer="fixture")
    event = RuntimeEventReference(event_id="paused-event", timestamp="2026-12-10T00:00:00+00:00",
        event_sequence=1, intent_sha256="d" * 64, row_sha256="e" * 64)
    link = FrameworkMessageRecoveryLink(task_id="paused-successor", predecessor_task_id="paused-origin",
        predecessor_attempt_id="paused-attempt", predecessor_owner_epoch=1, budget_sha256="budget",
        admitted_at=datetime.now(timezone.utc), resume_phase="native_continuing",
        source_sha256=approval_value_hash(manifest), execution_sha256=approval_value_hash(execution_request),
        model_calls_sha256="f" * 64, pending_sha256="1" * 64, pending_sha256_version=8,
        native_pending_proof=proof.model_dump(mode="json"), pending_source=source,
        native_event_references=[event.model_dump(mode="json")])
    candidate = stage_record(schema_version=61, task_id="paused-origin", binding_id=binding.binding_id,
        phase="runtime_submitted", source_manifest=manifest, source_sha256=approval_value_hash(manifest),
        execution_request=execution_request, execution_sha256=approval_value_hash(execution_request),
        recoveries=[link.model_dump(mode="json")])

    assert validate_message_stage(candidate).recoveries[0].pending_sha256_version == 8
    with pytest.raises(TaskDeferred, match="framework_subagent_recovery_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=61).require_message_stage_format(candidate)
    reader = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    with pytest.raises(TaskDeferred, match="framework_subagent_recovery_unavailable"):
        reader.require_message_stage_format(candidate)
    requested = {**link.model_dump(mode="json"), "pause_request_sha256": "2" * 64}
    parking = {**candidate, "schema_version": 63, "recoveries": [requested]}
    assert validate_message_stage(parking).recoveries[0].pause_request_sha256 == "2" * 64
    assert reader.require_message_stage_format(parking).schema_version == 63
    partial = {**parking, "schema_version": 64}
    assert validate_message_stage(partial).recoveries[0].native_event_references == requested["native_event_references"]
    assert reader.require_message_stage_format(partial).schema_version == 64
    extension = event.model_copy(update={"event_id": "parked", "event_sequence": 2}).model_dump(mode="json")
    following = {**requested, "task_id": "second", "predecessor_task_id": link.task_id,
        "predecessor_attempt_id": "first-attempt", "predecessor_owner_epoch": 2,
        "pending_sha256": "3" * 64, "native_event_references": [*requested["native_event_references"], extension]}
    advanced = {**parking, "schema_version": 66, "recoveries": [requested, following]}
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=65).require_message_stage_format(advanced)
    assert validate_message_stage(advanced).recoveries[1].pending_sha256 == "3" * 64
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="pause projection"):
        validate_message_stage({**advanced, "schema_version": 65})
    for drift in ({"native_event_references": [extension]}, {"pending_sha256": requested["pending_sha256"]},
                  {"pause_request_sha256": "4" * 64}, {"predecessor_owner_epoch": 1},
                  {"model_calls_sha256": "5" * 64}, {"native_event_references": requested["native_event_references"]}):
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="pause projection"):
            validate_message_stage({**advanced, "recoveries": [requested, {**following, **drift}]})
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=63).require_message_stage_format(partial)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="pause request"):
        validate_message_stage({**candidate, "schema_version": 63})
    with pytest.raises(TaskDeferred, match="framework_subagent_recovery_unavailable"):
        reader.require_message_stage_format({**candidate, "schema_version": 63})
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="Inherited pause"):
        validate_message_stage({**parking, "schema_version": 62})
    with pytest.raises(FrameworkMessageStageRecoveryRequired):
        validate_message_stage({**candidate, "schema_version": 60})
    malformed = {**candidate, "recoveries": [{**link.model_dump(mode="json"), "native_event_references": None}]}
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="callback event references"):
        validate_message_stage(malformed)
    foreign_source = source.model_copy(update={"task_id": "foreign-task"})
    malformed = {**candidate, "recoveries": [{**link.model_dump(mode="json"),
        "pending_source": foreign_source.model_dump(mode="json")}]}
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="exact original producer"):
        validate_message_stage(malformed)
    model_proof = proof.model_copy(update={"next_nodes": ("model",)})
    malformed = {**candidate, "recoveries": [{**link.model_dump(mode="json"),
        "native_pending_proof": model_proof.model_dump(mode="json")}]}
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="exact original producer"):
        validate_message_stage(malformed)


def test_missing_stage_version_keeps_the_original_default_without_rewriting_input():
    from src.runtime.framework_message_stages import validate_message_stage

    value = stage_record()
    del value["schema_version"]
    FrameworkWorkerCapabilities("a" * 64, True).require_message_stage_format(value)
    assert validate_message_stage(value).schema_version == 3 and "schema_version" not in value


@pytest.mark.parametrize("version,reason", [(None, "framework_message_stage_format_unavailable"),
    *[(value, "framework_message_stage_unavailable") for value in (True, "3", 3.0, 0,
        max(get_args(FrameworkMessageStage.model_fields["schema_version"].annotation)) + 1)]])
def test_stage_format_requires_an_explicit_supported_integer_version(version, reason):
    with pytest.raises(TaskDeferred, match=reason):
        FrameworkWorkerCapabilities("a" * 64, True).require_message_stage_format(stage_record(schema_version=version))


@pytest.mark.parametrize("value", [None, [], "future-stage", 3])
def test_nonobject_stage_is_not_confused_with_a_missing_stage(value):
    with pytest.raises(TaskDeferred, match="framework_message_stage_format_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True).require_message_stage_format(value)


@pytest.mark.parametrize("key", ["recoveries", "approval_finalizations", "approval_settlements", "approval_paused_settlements", "approval_paused_finalizations"])
def test_unknown_stage_lineage_fields_defer_before_execution(key):
    from src.schemas.framework_message_stage import FrameworkMessageRecoveryLink

    link = FrameworkMessageRecoveryLink(task_id="next", predecessor_task_id="task-1",
        predecessor_attempt_id="attempt-1", predecessor_owner_epoch=1, budget_sha256="budget",
        admitted_at=datetime.now(timezone.utc)).model_dump(mode="json")
    link["resume_phase"] = {"recoveries": "submitted", "approval_finalizations": "finalizing",
        "approval_settlements": "settling", "approval_paused_settlements": "pause_settling",
        "approval_paused_finalizations": "pause_finalizing"}[key]
    link["future_field"] = "private-lineage-input"
    with pytest.raises(TaskDeferred, match="framework_message_stage_format_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True).require_message_stage_format(stage_record(**{key: [link]}))


def test_format_compatibility_neither_recurses_into_metadata_nor_grants_recovery_authority():
    from src.runtime.framework_message_stages import validate_message_stage, FrameworkMessageStageRecoveryRequired
    from src.schemas.framework_approval import approval_value_hash

    manifest = {"application_metadata": {"schema_version": 99, "future_field": True,
        "runtime_result_asset": {"schema_version": 99}}}
    value = stage_record(phase="orchestrating", source_manifest=manifest,
        source_sha256=approval_value_hash(manifest))
    caps = FrameworkWorkerCapabilities("a" * 64, True)
    caps.require_message_stage_format(value)
    assert validate_message_stage(value).source_manifest == manifest
    value["source_sha256"] = "0" * 64
    caps.require_message_stage_format(value)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="asset integrity"):
        validate_message_stage(value)


def approval_receipt_record(**changes):
    from src.schemas.framework_approval import FrameworkDecisionReceipt

    value = FrameworkDecisionReceipt(decision_id="decision", approval_id="approval", decision={"type": "approve"},
        decision_hash="hash", state="queued", created_at=datetime.now(timezone.utc)).model_dump(mode="json")
    value.update(changes)
    return value


@pytest.mark.parametrize("changes", [{"future_field": None},
    {"proof": {"format_version": "langgraph-next"}},
    {"proof": {"application": {"format_version": "langgraph-next"}}}])
def test_receipt_format_reader_rejects_strict_fields_and_declared_future_native_protocol(changes):
    with pytest.raises(TaskDeferred, match="framework_approval_receipt_format_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True).require_approval_journal_format(
            "receipt", approval_receipt_record(**changes))


@pytest.mark.parametrize("version", [1, 2])
def test_receipt_retains_both_tool_projection_readers(version):
    from src.schemas.framework_tool_projection import FrameworkToolProjection, TOOL_PROJECTION_KEY
    from tests.test_framework_tool_projection import sample

    binding, source, material = sample()
    if version == 2:
        material = FrameworkToolProjection.capture(binding=binding, source=source, record=material.record,
            message=material.message, model_content=material.model_content,
            runtime_message={"role": "tool", "tool_call_id": material.record.call_id,
                "name": material.record.tool_key, "content": "original-runtime-slot"})
    proof = {"application": {TOOL_PROJECTION_KEY: material.model_dump(mode="json")}}
    FrameworkWorkerCapabilities("a" * 64, True).require_approval_journal_format("receipt", approval_receipt_record(proof=proof))


@pytest.mark.parametrize("change", ["schema_version", "future_field", "digest"])
def test_receipt_typed_material_uses_original_codec_without_relabeling_integrity_errors(change):
    from pydantic import ValidationError
    from src.schemas.framework_tool_projection import TOOL_PROJECTION_KEY
    from tests.test_framework_tool_projection import sample

    _, _, original = sample()
    material = original.model_dump(mode="json")
    material[change if change != "digest" else "model_content"] = 99 if change == "schema_version" else "private-input"
    value = approval_receipt_record(proof={"application": {TOOL_PROJECTION_KEY: material}})
    expected = ValidationError if change == "digest" else TaskDeferred
    with pytest.raises(expected):
        FrameworkWorkerCapabilities("a" * 64, True).require_approval_journal_format("receipt", value)


def test_receipt_proof_metadata_is_not_a_recursive_format_whitelist():
    proof = {"format_version": "langgraph-1.2.12", "metadata": {"format_version": "future", "schema_version": 99},
        "application": {"format_version": "langgraph-1.2.12", "metadata": {"future_field": True}}}
    FrameworkWorkerCapabilities("a" * 64, True).require_approval_journal_format("receipt", approval_receipt_record(proof=proof))


def test_receipt_format_accepts_the_mapping_contract_of_database_rows():
    from types import MappingProxyType

    FrameworkWorkerCapabilities("a" * 64, True).require_approval_journal_format(
        "receipt", MappingProxyType(approval_receipt_record()))


def recovery_proof_record(scope):
    from src.schemas.framework_message_stage import (
        FrameworkMessageRecoveryLink, FrameworkApprovalPausedSettlementIntent, FrameworkApprovalPausedFinalizationIntent,
    )

    if scope is None:
        return {"schema_version": 1, "origin_task_id": "origin", "origin_attempt_id": "attempt",
            "decision_id": "decision", "native_consumed": False}
    field = "finalization" if scope in ("application_finalization", "paused_application_finalization") else "settlement"
    paused = scope == "paused_application_settlement"
    paused_finalization = scope == "paused_application_finalization"
    reader = (FrameworkApprovalPausedFinalizationIntent if paused_finalization else
        FrameworkApprovalPausedSettlementIntent if paused else FrameworkMessageRecoveryLink)
    link = reader(task_id="successor", predecessor_task_id="origin",
        predecessor_attempt_id="attempt", predecessor_owner_epoch=1, budget_sha256="budget",
        admitted_at=datetime.now(timezone.utc), resume_phase="pause_finalizing" if paused_finalization else
            "pause_settling" if paused else "finalizing" if field == "finalization" else "settling")
    return {"schema_version": 5 if paused_finalization else 4 if paused else 2 if field == "finalization" else 3, "scope": scope,
        "origin_task_id": "origin", "origin_attempt_id": "attempt", "decision_id": "decision",
        field: link.model_dump(mode="json")}


@pytest.mark.parametrize("scope", [None, "application_finalization", "application_settlement", "paused_application_settlement", "paused_application_finalization"])
@pytest.mark.parametrize("version", [True, "2", 2.0, 0, 99, None])
def test_recovery_proof_requires_a_supported_explicit_integer_version(scope, version):
    value = recovery_proof_record(scope)
    value["schema_version"] = version
    with pytest.raises(TaskDeferred, match="framework_recovery_proof_format_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True).require_recovery_proof_format(value)


@pytest.mark.parametrize("scope", ["future_application_scope", "", [], {}, 1])
def test_unknown_recovery_scope_is_a_format_wait_not_native_authority(scope):
    value = recovery_proof_record(None)
    value["scope"] = scope
    with pytest.raises(TaskDeferred, match="framework_recovery_proof_format_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True).require_recovery_proof_format(value)


@pytest.mark.parametrize("scope", [None, "future_application_scope", [], {}, 1])
def test_settlement_scope_routing_rejects_unknown_values_without_granting_authority(scope):
    from src.runtime.framework_approval_settlement import is_settlement_task, is_paused_settlement_work

    row = {"operation": "approval_recover", "input_payload": {"recovery_proof": {"scope": scope}}}
    assert not is_settlement_task(row) and not is_paused_settlement_work(row)


@pytest.mark.parametrize("scope", [None, "application_finalization", "application_settlement", "paused_application_settlement", "paused_application_finalization"])
def test_recovery_proof_reader_preserves_existing_version_defaults_and_input(scope):
    from copy import deepcopy

    caps = FrameworkWorkerCapabilities("a" * 64, True)
    value = recovery_proof_record(scope)
    before = deepcopy(value)
    caps.require_recovery_proof_format(value)
    assert value == before
    del value["schema_version"]
    caps.require_recovery_proof_format(value)
    assert "schema_version" not in value  # Parsing is not an issued recovery proof.


@pytest.mark.parametrize("scope", ["application_finalization", "application_settlement", "paused_application_settlement", "paused_application_finalization"])
@pytest.mark.parametrize("nested", [False, True])
def test_scoped_proofs_reuse_strict_readers_without_exposing_future_input(scope, nested):
    value = recovery_proof_record(scope)
    field = "finalization" if scope in ("application_finalization", "paused_application_finalization") else "settlement"
    (value[field] if nested else value)["future_field"] = "private-proof-input"
    with pytest.raises(TaskDeferred, match="framework_recovery_proof_format_unavailable") as caught:
        FrameworkWorkerCapabilities("a" * 64, True).require_recovery_proof_format(value)
    assert caught.value.__suppress_context__ and "private-proof-input" not in str(caught.value)


@pytest.mark.parametrize("scope", ["application_finalization", "application_settlement", "paused_application_settlement", "paused_application_finalization"])
def test_known_scoped_proof_validation_error_is_not_mislabeled_as_a_new_format(scope):
    from pydantic import ValidationError

    value = recovery_proof_record(scope)
    field = "finalization" if scope in ("application_finalization", "paused_application_finalization") else "settlement"
    value[field]["predecessor_owner_epoch"] = -1
    with pytest.raises(ValidationError):
        FrameworkWorkerCapabilities("a" * 64, True).require_recovery_proof_format(value)


def test_native_recovery_proof_keeps_free_metadata_without_recursive_format_checks():
    value = recovery_proof_record(None)
    value.update(future_field={"schema_version": 99}, metadata={"scope": "future_application_scope"})
    FrameworkWorkerCapabilities("a" * 64, True).require_recovery_proof_format(value)


@pytest.mark.parametrize("value", [None, [], 1, "future-proof"])
def test_present_nonobject_recovery_proof_is_not_read_as_an_absent_proof(value):
    with pytest.raises(TaskDeferred, match="framework_recovery_proof_format_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True).require_recovery_proof_format(value)


@pytest.mark.parametrize("version", [True, "2", 2.0, 0, 3, None, [], {}])
def test_command_reader_requires_an_exact_supported_wire_version(version):
    wire = command(binding()).model_dump(mode="json")
    wire["schema_version"] = version
    with pytest.raises(TaskDeferred, match="framework_command_format_unavailable"):
        FrameworkWorkerCapabilities.require_command_format(wire)
    assert not FrameworkWorkerCapabilities("a" * 64, True).can_reclaim_delivery(wire)


@pytest.mark.parametrize("nested", [False, True])
@pytest.mark.parametrize("fingerprint", [False, True])
def test_command_reader_uses_strict_envelope_and_binding_codecs(nested, fingerprint):
    wire = command(binding()).model_dump(mode="json")
    if not fingerprint:
        wire["runtime_binding"].pop("fingerprint")
    (wire["runtime_binding"] if nested else wire)["future_field"] = "private-command-input"
    with pytest.raises(TaskDeferred, match="framework_command_format_unavailable") as caught:
        FrameworkWorkerCapabilities.require_command_format(wire)
    assert caught.value.__suppress_context__ and "private-command-input" not in str(caught.value)


@pytest.mark.parametrize("change", ["task_id", "priority", "missing_request", "thread_id", "fingerprint", "session_id"])
def test_command_reader_preserves_known_constraint_and_identity_errors(change):
    from pydantic import ValidationError

    wire = command(binding()).model_dump(mode="json")
    if change == "missing_request":
        del wire["request_id"]
    elif change in {"thread_id", "fingerprint"}:
        wire["runtime_binding"][change] = "0" * 64
    else:
        wire[change] = {"task_id": "", "priority": 101, "session_id": "other-session"}[change]
    with pytest.raises(ValidationError):
        FrameworkWorkerCapabilities.require_command_format(wire)
    assert FrameworkWorkerCapabilities("a" * 64, True).can_reclaim_delivery(wire)


@pytest.mark.parametrize("value", [None, [], "future-command", 2])
def test_command_reader_keeps_nonobject_data_errors_visible(value):
    with pytest.raises(ValueError, match="must be an object"):
        FrameworkWorkerCapabilities.require_command_format(value)


@pytest.mark.parametrize("explicit_version", [False, True])
def test_command_reader_never_promotes_a_legacy_envelope(explicit_version):
    wire = command(binding()).model_dump(mode="json", exclude={"runtime_binding"})
    if explicit_version:
        wire["schema_version"] = 1
    else:
        del wire["schema_version"]
    with pytest.raises(ValueError, match="requires a schema_version=2"):
        FrameworkWorkerCapabilities.require_command_format(wire)


@pytest.mark.asyncio
async def test_command_format_is_checked_without_database_lookup_or_execution():
    tasks = _Tasks(stored_task(binding()))

    async def unexpected(*args, **kwargs):
        pytest.fail("Unknown command must not perform a durable task lookup")

    tasks.get = unexpected
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None)
    dispatcher._execute = unexpected
    wire = command(binding()).model_dump(mode="json")
    wire["future_field"] = "private-command-input"
    with pytest.raises(TaskDeferred, match="framework_command_format_unavailable"):
        await dispatcher.handle_v2(QueuedTask("future-command", wire), worker_id="command-reader")
    assert tasks.claimed == []


def test_command_reader_keeps_free_payload_metadata_and_original_wire_untouched():
    from copy import deepcopy

    original = command(binding())
    wire = original.model_dump(mode="json")
    wire["payload"] = {"schema_version": 99, "metadata": {"operation": "future", "future_field": True}}
    before = deepcopy(wire)
    parsed = FrameworkWorkerCapabilities.require_command_format(wire)
    assert FrameworkWorkerCapabilities("a" * 64, True).can_reclaim_delivery(wire)
    assert not FrameworkWorkerCapabilities("b" * 64, True).can_reclaim_delivery(wire)
    assert not FrameworkWorkerCapabilities("a" * 64, False).can_reclaim_delivery(wire)
    assert isinstance(parsed, AgentTaskCommandV2) and parsed.payload == before["payload"]
    assert parsed.runtime_binding == original.runtime_binding and wire == before
