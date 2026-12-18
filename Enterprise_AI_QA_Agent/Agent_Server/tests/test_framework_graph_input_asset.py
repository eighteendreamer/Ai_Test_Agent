"""Contract tests for the immutable Deep Agents graph input asset."""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone

import pytest

from tests.test_framework_model_admission import admission
from tests.test_framework_message_stages import selected
from tests.test_agent_task_dispatch import harness


def _run_native_pause_resume_worker(settings, prefix, binding, result_key, ack_gate=None, settlement_only=False,
                                    finalization_gate=None, finalization_only=False, freeze_gate=None, pause_after_model=False,
                                    tool_key=None):
    """Execute the queued native pause continuation in a fresh Worker process."""
    import asyncio
    import json
    from types import SimpleNamespace
    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage
    from pydantic import PrivateAttr
    from redis.asyncio import Redis

    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from src.application.runtime.tool_job_service import ToolJobService
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.registry.tools import ToolRegistry
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore
    from src.runtime.redis_task_worker import RedisTaskWorker
    from tests.test_agent_task_dispatch import Runtime, build_services, fixture_resources
    from tests.test_framework_approval_runtime import build_runtime

    async def run():
        redis = Redis.from_url(settings.database.redis_url, decode_responses=True)
        resources = fixture_resources(settings, prefix, redis)
        await resources.connect()
        h = SimpleNamespace(settings=settings, effects=[], registry=ToolRegistry())
        h.store, tasks, sessions, dispatcher = build_services(settings, Runtime(), resources)
        h.jobs = ToolJobService(PostgresToolJobStore(settings))
        h.provider = DeepAgentCheckpointProvider(settings)
        if tool_key is not None:
            from src.schemas.agent import ToolDescriptor

            h.registry.register_dynamic(ToolDescriptor(key=tool_key, name="Inspect value", category="execution",
                description="Inspect a test value", permission_level="ask", input_schema={"type": "object",
                    "properties": {"value": {"type": "string"}}, "required": ["value"]}), tool_key)
        build_runtime(h)
        sessions._runtime_service = h.runtime
        dispatcher._framework_native_reader = h.runtime._deep_agent_bound_runtime_adapter.open_native_reader
        dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(binding.dependency_lock_sha256, True))

        class ChildModel(FakeMessagesListChatModel):
            _calls: int = PrivateAttr(default=0)

            def bind_tools(self, tools, **kwargs):
                return self

            async def ainvoke(self, *args, **kwargs):
                self._calls += 1
                await redis.incr(f"{prefix}:native-resume-child-model-calls")
                result = await super().ainvoke(*args, **kwargs)
                if pause_after_model:
                    await redis.lpush(f"{prefix}:native-pause-inflight", "model-returned")
                    assert await redis.blpop(f"{prefix}:native-pause-release", timeout=50) is not None
                return result

        model = ChildModel(responses=[AIMessage(content="cross-process resume model call")])

        async def resolve(_key):
            return model

        h.runtime._deep_agent_bound_runtime_adapter._model_resolver = resolve
        if freeze_gate is not None:
            from src.runtime.framework_runtime_results import FrameworkRuntimeResults

            async def wait_before_freeze(_results, _owner, **_kwargs):
                await redis.lpush(freeze_gate, "native-result-before-asset")
                await asyncio.Event().wait()

            FrameworkRuntimeResults.freeze = wait_before_freeze
        if ack_gate is not None:
            from src.runtime.framework_message_stages import FrameworkMessageStages

            async def wait_before_ack(_stages, _owner, _reference):
                await redis.lpush(ack_gate, "application-committed")
                await asyncio.Event().wait()

            FrameworkMessageStages.projected_pause_resume = wait_before_ack
        actual_finalizer = sessions._finalize_runtime_result

        async def finalize(**kwargs):
            if finalization_gate is not None:
                assert kwargs.get("projection_asset") is not None
                await redis.lpush(finalization_gate, "result-frozen")
                await asyncio.Event().wait()
            if settlement_only:
                raise AssertionError("settlement Worker cannot enter finalizer")
            await redis.incr(f"{prefix}:native-resume-child-finalizer-calls")
            return await actual_finalizer(**kwargs)

        sessions._finalize_runtime_result = finalize
        if settlement_only or finalization_only:
            async def forbid_execution(*_args, **_kwargs):
                raise AssertionError("result-only Worker cannot enter Runtime")

            h.runtime.resume_turn = forbid_execution
            h.runtime.execute_turn = forbid_execution
        queue = RedisTaskQueue(settings.database.redis_url,
            stream=settings.orchestration.agent_task_v2_stream,
            group="cross-process-native-resume", client=redis)
        await queue.connect()
        try:
            worker = RedisTaskWorker(queue, consumer="cross-process-native-resume",
                handler=lambda delivery: dispatcher.handle_v2(
                    delivery, worker_id="cross-process-native-resume"), block_ms=1, reclaim_idle_ms=100)
            processed = await worker.run_once()
            await redis.set(result_key, json.dumps({
                "processed": processed,
                "model_calls": model._calls,
            }))
            assert processed == 1
        except BaseException as exc:
            await redis.set(result_key, json.dumps({
                "error_type": type(exc).__name__,
                "error": str(exc)[:400],
            }))
            raise
        finally:
            await h.provider.close()
            await queue.close()
            await resources.close()
            await redis.aclose()

    asyncio.run(run())


async def observe_natural_native_owner_expiry(h, task):
    """Observe a killed Worker's original short lease; never rewrite it."""
    import asyncio
    import json
    from pathlib import Path
    from time import monotonic
    from uuid import uuid4

    from src.schemas.runtime_binding import RuntimeExecutionOwner
    from tests.test_framework_task_control import owner_row

    before = owner_row(h, expiration_diagnostics=True)
    assert (before["task_id"], before["attempt_id"], before["worker_id"]) == (task.id, task.attempt_id, task.worker_id)
    remaining = -before["expiration_lag_ms"] / 1000
    assert 0 < remaining <= 2, {"owner_remaining_seconds": remaining}
    started = monotonic()
    async with asyncio.timeout(10):
        while True:
            after = owner_row(h, expiration_diagnostics=True)
            assert after["expires_at"] == before["expires_at"]
            assert after["owner_epoch"] == before["owner_epoch"]
            assert after["execution_state"] == "running"
            assert await h.tasks.get(task.id) == task
            if after["expired"]:
                break
            await asyncio.sleep(.05)
    elapsed = monotonic() - started
    assert elapsed < 10
    Path(f".codex-logs/native-natural-expiry-{h.prefix}-{uuid4().hex}.json").write_text(json.dumps({
        "task_id": task.id, "attempt_id": task.attempt_id,
        "owner_remaining_seconds_after_kill": float(remaining), "natural_expiry_wait_host_seconds": elapsed,
        "owner_expires_at": before["expires_at"].isoformat(), "owner_epoch": before["owner_epoch"],
        "observed_expired_at": after["observed_at"].isoformat(),
        "configured_pg_lease_seconds": h.settings.orchestration.turn_execution_lease_seconds,
        "configured_resource_lease_seconds": h.settings.orchestration.resource_default_lease_seconds,
    }, indent=2), encoding="utf-8")
    return RuntimeExecutionOwner(binding=h.binding, task_id=task.id, attempt_id=task.attempt_id,
        worker_id=task.worker_id, owner_epoch=before["owner_epoch"], owner_token=before["owner_token"])


async def reap_naturally_expired_native_resources(h):
    import asyncio

    async with asyncio.timeout(10):
        while any(item["session_id"] == h.session_id for item in await h.resources.list_active()):
            await asyncio.sleep(.05)
    await h.resources.reap_expired()


def prepared_graph_input(binding, trace_id, *, identity=None, initial_state=None, feature_flags=None, context=None):
    from src.schemas.framework_graph_input import (
        FrameworkProjectionIdentity, FrameworkRuntimePreparation, graph_input_asset,
    )

    identity = identity or FrameworkProjectionIdentity(binding=binding, assistant_message_id="prepared-assistant",
        snapshot_id="prepared-snapshot", snapshot_version=1, snapshot_created_at=datetime(2026, 10, 27))
    state = initial_state if initial_state is not None else {
        "session_id": binding.session_id, "turn_id": binding.turn_id, "trace_id": trace_id,
        "selected_model_key": "primary", "selected_model_name": "Original display name",
        "context_bundle": {"runtime_binding": binding.model_dump(mode="json")},
        "event_log": [{"type": "runtime.turn_started", "payload": {"message": "original"}}],
    }
    return graph_input_asset(session_id=binding.session_id, turn_id=binding.turn_id, trace_id=trace_id,
        model_key="primary", checkpoint_namespace=binding.checkpoint_namespace, system_prompt="system",
        messages=[], framework_messages=[], context=context or {"skill_keys": ["original-skill"]}, business_tool_keys=[],
        interrupt_tool_keys=[], feature_flags=feature_flags or {},
        runtime_preparation=FrameworkRuntimePreparation(identity=identity, initial_state=state))


def expected_graph_stage_version(stage, *, minimum):
    """Keep feature-specific stage floors without assuming a fixture's graph format."""
    from src.schemas.framework_graph_input import parse_graph_input_asset

    manifest = stage.source_manifest or {}
    graphs = ([manifest["graph_input_asset"]] if "graph_input_asset" in manifest else [])
    graphs.extend(item["graph_input_asset"] for item in manifest.get("approval_graph_inputs", {}).values())
    return max([minimum, *[parse_graph_input_asset(raw).required_message_stage_version for raw in graphs]])


def assert_submitted_worker_stage(stage, *, submitted_session=None):
    """The official Worker freezes the Session transition independently of its graph format."""
    from src.runtime.framework_message_stages import message_runtime_source_hash
    from src.schemas.framework_message_stage import FrameworkSubmissionSource

    manifest = stage.source_manifest
    assert "graph_input_asset" in manifest
    assert expected_graph_stage_version(stage, minimum=1) == 32
    assert stage.schema_version == 65
    source = FrameworkSubmissionSource.model_validate(manifest["submission_source"])
    assert source.before_sha256 == manifest["runtime_source_sha256"]
    assert source.after_sha256 != source.before_sha256
    if submitted_session is not None:
        assert source.after_sha256 == message_runtime_source_hash(submitted_session, stage.user_message_id)


def test_prepared_graph_input_round_trip_and_nested_copy():
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from tests.test_runtime_binding_persistence import make_binding

    asset = prepared_graph_input(make_binding("session-1", "turn-1"), "trace-1")
    state = asset.runtime_preparation.initial_state
    copied = prepared_graph_input(asset.runtime_preparation.identity.binding, "trace-1", initial_state=state)
    state["event_log"][0]["payload"]["message"] = "mutated after freeze"
    assert copied.runtime_preparation.initial_state["event_log"][0]["payload"]["message"] == "original"
    assert parse_graph_input_asset(copied.model_dump(mode="json")) == copied
    assert copied.schema_version == 2


@pytest.mark.parametrize("changed", [None, "missing_flag", "missing_marker", "bool_flag", "bool_marker", "future_flag", "missing_native_pause"])
def test_approval_pause_eligibility_is_frozen_in_prepared_stage37(changed):
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred
    from tests.test_runtime_binding_persistence import make_binding
    from src.application.deep_agents.runtime_adapter import _native_schema_input
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    legacy = prepared_graph_input(make_binding("session-1", "turn-1"), "trace-1")
    assert parse_graph_input_asset(legacy.model_dump(mode="json")) == legacy
    assert legacy.required_message_stage_version == 12
    raw = legacy.model_dump(mode="json")
    flags, context = raw["feature_flags"], raw["runtime_preparation"]["initial_state"]["context_bundle"]
    flags.update(read_only_filesystem=False, cognitive_planning=False, cognitive_subagents=False, governed_tools=True,
        framework_pause_version=1, framework_approval_pause_version=1)
    context.update(framework_pause_version=1, framework_approval_pause_version=1)
    if changed == "missing_flag":
        flags.pop("framework_approval_pause_version")
    elif changed == "missing_marker":
        context.pop("framework_approval_pause_version")
    elif changed in {"bool_flag", "future_flag"}:
        flags["framework_approval_pause_version"] = True if changed == "bool_flag" else 2
    elif changed == "bool_marker":
        context["framework_approval_pause_version"] = True
    elif changed == "missing_native_pause":
        flags.pop("framework_pause_version")
        context.pop("framework_pause_version")
    raw["asset_sha256"] = approval_value_hash({k:v for k,v in raw.items() if k != "asset_sha256"})
    if changed is not None:
        with pytest.raises(ValueError):
            parse_graph_input_asset(raw)
    else:
        value = parse_graph_input_asset(raw)
        assert value.required_message_stage_version == 37
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            FrameworkWorkerCapabilities("a"*64, True, message_stage_max_version=36).require_message_stage(37)
        FrameworkWorkerCapabilities("a"*64, True).require_message_stage(37)
        source = RuntimeCheckpointSource(binding=legacy.runtime_preparation.identity.binding, owner_epoch=1,
            task_id="source-task", attempt_id="source-attempt", worker_id="source-worker")
        assert _native_schema_input(raw, source) == value


@pytest.mark.parametrize("changed", [None, "missing_marker", "missing_eligibility", "bool_flag", "future_flag"])
def test_approval_checkpoint_pause_requires_stage39_and_frozen_preparation(changed):
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred
    from tests.test_runtime_binding_persistence import make_binding
    from src.application.deep_agents.runtime_adapter import _native_schema_input
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    asset = prepared_graph_input(make_binding("session-1", "turn-1"), "trace-1")
    raw = asset.model_dump(mode="json")
    flags, context = raw["feature_flags"], raw["runtime_preparation"]["initial_state"]["context_bundle"]
    flags.update(read_only_filesystem=False, cognitive_planning=False, cognitive_subagents=False, governed_tools=True,
        framework_pause_version=1, framework_approval_pause_version=1, framework_approval_checkpoint_pause_version=1)
    context.update(framework_pause_version=1, framework_approval_pause_version=1, framework_approval_checkpoint_pause_version=1)
    if changed == "missing_marker":
        context.pop("framework_approval_checkpoint_pause_version")
    elif changed == "missing_eligibility":
        flags.pop("framework_approval_pause_version")
        context.pop("framework_approval_pause_version")
    elif changed in {"bool_flag", "future_flag"}:
        flags["framework_approval_checkpoint_pause_version"] = True if changed == "bool_flag" else 2
    raw["asset_sha256"] = approval_value_hash({k: v for k, v in raw.items() if k != "asset_sha256"})
    if changed is not None:
        with pytest.raises(ValueError):
            parse_graph_input_asset(raw)
    else:
        parsed = parse_graph_input_asset(raw)
        assert parsed.required_message_stage_version == 39
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            FrameworkWorkerCapabilities("a"*64, True, message_stage_max_version=38).require_message_stage(39)
        FrameworkWorkerCapabilities("a"*64, True).require_message_stage(39)
        source = RuntimeCheckpointSource(binding=asset.runtime_preparation.identity.binding, owner_epoch=1,
            task_id="source-task", attempt_id="source-attempt", worker_id="source-worker")
        assert _native_schema_input(raw, source) == parsed


@pytest.mark.parametrize("changed", [None, "legacy_format", "boundary", "resume_type", "resume_turn", "hash"])
def test_approval_checkpoint_pause_codec_preserves_decision_authority(changed):
    from src.schemas.framework_graph_input import FrameworkNativePause

    raw = {"schema_version": 2, "protocol": "enterprise_ai_qa_agent.framework_pause.v1", "turn_id": "turn-1",
        "boundary": "waiting_approval", "reason": "hold", "interrupt_id": "native-review", "checkpoint_id": "checkpoint",
        "task_id": "native-tools", "task_name": "tools", "task_path": ["pull", "tools"],
        "resume_value": {"type": "framework_approval_checkpoint_resume", "turn_id": "turn-1", "interrupts_sha256": "a"*64}}
    if changed == "legacy_format":
        raw["schema_version"] = 1
    elif changed == "boundary":
        raw["boundary"] = "before_model"
    elif changed == "resume_type":
        raw["resume_value"]["type"] = "approve"
    elif changed == "resume_turn":
        raw["resume_value"]["turn_id"] = "other-turn"
    elif changed == "hash":
        raw["resume_value"]["interrupts_sha256"] = "invalid"
    if changed is not None:
        with pytest.raises(ValueError):
            FrameworkNativePause.model_validate(raw)
    else:
        assert FrameworkNativePause.model_validate(raw).model_dump(mode="json") == raw


@pytest.mark.parametrize("field", ["resume_value", "task_path", "checkpoint_id"])
def test_framework_native_pause_identity_rejects_checkpoint_or_resume_drift(field):
    from src.schemas.framework_graph_input import FrameworkNativePause

    pause = {
        "schema_version": 1,
        "protocol": "enterprise_ai_qa_agent.framework_pause.v1",
        "turn_id": "turn-pause-contract",
        "boundary": "after_model",
        "reason": "pause at the current graph boundary",
        "interrupt_id": "interrupt-pause-contract",
        "checkpoint_id": "checkpoint-pause-contract",
        "task_id": "task-pause-contract",
        "task_name": "framework_pause.after_model",
        "task_path": ["framework_pause.after_model"],
        "resume_value": {"type": "framework_pause_resume", "turn_id": "turn-pause-contract"},
    }
    assert FrameworkNativePause.model_validate(pause).model_dump() == pause
    changed = deepcopy(pause)
    if field == "resume_value":
        changed[field]["turn_id"] = "other-turn"
    elif field == "task_path":
        changed[field] = []
    else:
        changed[field] = ""
    with pytest.raises(ValueError):
        FrameworkNativePause.model_validate(changed)


@pytest.mark.parametrize("changed", [None, "missing_flag", "missing_marker", "bool_flag", "future_flag",
    "future_schema", "bool_schema", "unknown_field", "bad_stage", "missing_stage", "missing_source", "future_source", "missing_result"])
def test_terminal_event_rules_require_prepared_stage21_and_preserve_legacy(changed):
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred
    from tests.test_runtime_binding_persistence import make_binding

    legacy = prepared_graph_input(make_binding("session-1", "turn-1"), "trace-1")
    raw = legacy.model_dump(mode="json")
    assert parse_graph_input_asset(raw).model_dump(mode="json") == raw
    context = raw["runtime_preparation"]["initial_state"]["context_bundle"]
    raw["feature_flags"]["result_projection_version"] = 1
    context["framework_result_projection_version"] = 1
    stage20 = deepcopy(raw)
    stage20["asset_sha256"] = approval_value_hash({key: value for key, value in stage20.items() if key != "asset_sha256"})
    assert parse_graph_input_asset(stage20).required_message_stage_version == 20
    raw["feature_flags"]["terminal_event_projection_version"] = 1
    context["framework_terminal_event_preparation"] = {"schema_version": 1,
        "timestamp_source": "native_checkpoint.ts", "pilot_stage": "DA-E4", "adapter_stage": "DA-E1"}
    if changed == "missing_flag":
        raw["feature_flags"].pop("terminal_event_projection_version")
    elif changed == "missing_marker":
        context.pop("framework_terminal_event_preparation")
    elif changed in {"bool_flag", "future_flag"}:
        raw["feature_flags"]["terminal_event_projection_version"] = True if changed == "bool_flag" else 2
    elif changed in {"future_schema", "bool_schema"}:
        context["framework_terminal_event_preparation"]["schema_version"] = 2 if changed == "future_schema" else True
    elif changed == "unknown_field":
        context["framework_terminal_event_preparation"]["future"] = True
    elif changed == "bad_stage":
        context["framework_terminal_event_preparation"]["adapter_stage"] = "future"
    elif changed == "missing_stage":
        context["framework_terminal_event_preparation"].pop("pilot_stage")
    elif changed == "missing_source":
        context["framework_terminal_event_preparation"].pop("timestamp_source")
    elif changed == "future_source":
        context["framework_terminal_event_preparation"]["timestamp_source"] = "application_commit"
    elif changed == "missing_result":
        context.pop("framework_result_projection_version")
        raw["feature_flags"].pop("result_projection_version")
    raw["asset_sha256"] = approval_value_hash({key: value for key, value in raw.items() if key != "asset_sha256"})
    if changed is not None:
        with pytest.raises(ValueError):
            parse_graph_input_asset(raw)
    else:
        parsed = parse_graph_input_asset(raw)
        assert parsed.model_dump(mode="json") == raw and parsed.required_message_stage_version == 21
        with pytest.raises(TaskDeferred):
            FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=20).require_message_stage(21)
        FrameworkWorkerCapabilities("a" * 64, True).require_message_stage(21)
        with pytest.raises(TaskDeferred):
            FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=21).require_message_stage(22)


@pytest.mark.parametrize("changed", [None, "approval", "decision", "mode", "epoch", "event", "bad_log", "bad_event", "bad_payload", "unknown", "digest"])
def test_approval_graph_preparation_has_an_exact_invocation_boundary(changed):
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_graph_input import FrameworkApprovalGraphInput
    from tests.test_runtime_binding_persistence import make_binding

    raw = prepared_graph_input(make_binding("session-1", "turn-1"), "trace-1").model_dump(mode="json")
    raw["runtime_preparation"]["initial_state"]["event_log"].append({"type": "turn.resumed", "payload": {
        "approval_id": "approval-1", "decision_id": "decision-1", "continue_from_checkpoint": False}})
    raw["asset_sha256"] = approval_value_hash({key: value for key, value in raw.items() if key != "asset_sha256"})
    value = dict(task_id="approval-task", attempt_id="attempt-1", owner_epoch=1,
        approval_id="approval-1", decision_id="decision-1", continue_from_checkpoint=False, graph_input_asset=raw)
    if changed in {"approval", "decision"}:
        value[changed + "_id"] = "foreign"
    elif changed == "mode":
        value["continue_from_checkpoint"] = 0
    elif changed == "epoch":
        value["owner_epoch"] = True
    elif changed == "unknown":
        value["future"] = True
    elif changed == "event":
        raw["runtime_preparation"]["initial_state"]["event_log"][-1]["type"] = "turn.completed"
        raw["asset_sha256"] = approval_value_hash({key: item for key, item in raw.items() if key != "asset_sha256"})
    elif changed in {"bad_log", "bad_event", "bad_payload"}:
        events = raw["runtime_preparation"]["initial_state"]["event_log"]
        if changed == "bad_log":
            raw["runtime_preparation"]["initial_state"]["event_log"] = "invalid"
        elif changed == "bad_event":
            events[-1] = "invalid"
        else:
            events[-1]["payload"] = "invalid"
        raw["asset_sha256"] = approval_value_hash({key: item for key, item in raw.items() if key != "asset_sha256"})
    elif changed == "digest":
        raw["system_prompt"] = "mutated"
    if changed is None:
        parsed = FrameworkApprovalGraphInput.model_validate(value)
        assert parsed.model_dump(mode="json") == value
    else:
        with pytest.raises(ValueError):
            FrameworkApprovalGraphInput.model_validate(value)


@pytest.mark.parametrize("flag,marker", [(True, 1), (4, 4), ("1", 1), (None, 1), (1, None), (1, True), (2, 1), (1, 2), (3, 2)])
def test_graph_tool_material_format_cannot_drift_from_prepared_runtime(flag, marker):
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from tests.test_runtime_binding_persistence import make_binding

    raw = prepared_graph_input(make_binding("session-1", "turn-1"), "trace-1").model_dump(mode="json")
    raw["feature_flags"]["tool_projection_version"] = flag
    if marker is not None:
        raw["runtime_preparation"]["initial_state"]["context_bundle"]["framework_tool_projection_version"] = marker
    raw["asset_sha256"] = approval_value_hash({key: value for key, value in raw.items() if key != "asset_sha256"})
    with pytest.raises(ValueError, match="projection material"):
        parse_graph_input_asset(raw)


@pytest.mark.parametrize("changed", ["binding", "trace", "model", "state", "digest", "future"])
def test_prepared_graph_input_rejects_drift_even_with_rehashed_envelope(changed):
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from src.schemas.framework_approval import approval_value_hash
    from tests.test_runtime_binding_persistence import make_binding

    asset = prepared_graph_input(make_binding("session-1", "turn-1"), "trace-1")
    raw = asset.model_dump(mode="json")
    if changed == "binding":
        raw["runtime_preparation"]["identity"]["binding"]["turn_id"] = "other-turn"
    elif changed in {"trace", "model"}:
        raw["trace_id" if changed == "trace" else "model_key"] = "other"
    elif changed == "state":
        raw["runtime_preparation"]["initial_state"]["context_bundle"] = {}
    elif changed == "future":
        raw["schema_version"] = 3
    if changed == "digest":
        raw["runtime_preparation"]["initial_state"]["selected_model_name"] = "changed"
    else:
        raw["asset_sha256"] = approval_value_hash({k: v for k, v in raw.items() if k != "asset_sha256"})
    with pytest.raises(ValueError):
        parse_graph_input_asset(raw)


def test_graph_input_asset_round_trips_and_binds_its_digest():
    from src.schemas.framework_graph_input import FrameworkGraphInputAsset, graph_input_asset

    asset = graph_input_asset(
        session_id="session-1",
        turn_id="turn-1",
        trace_id="trace-1",
        model_key="model-1",
        checkpoint_namespace="qa:v2",
        system_prompt="system",
        messages=[{"role": "user", "content": "inspect"}],
        framework_messages=[],
        context={"mode_key": "code_review"},
        business_tool_keys=["read-only"],
        interrupt_tool_keys=[],
        feature_flags={"cognitive_planning": False},
    )
    restored = FrameworkGraphInputAsset.model_validate_json(asset.model_dump_json())
    assert restored == asset
    assert len(asset.asset_sha256) == 64


@pytest.mark.parametrize("field", ["system_prompt", "messages", "context", "asset_sha256"])
def test_graph_input_asset_rejects_post_freeze_mutation(field):
    from src.schemas.framework_graph_input import graph_input_asset

    asset = graph_input_asset(
        session_id="session-1", turn_id="turn-1", trace_id="trace-1", model_key="model-1",
        checkpoint_namespace=None, system_prompt="system", messages=[], framework_messages=[],
        context={}, business_tool_keys=[], interrupt_tool_keys=[], feature_flags={},
    )
    record = asset.model_dump(mode="json")
    if field == "system_prompt":
        record[field] += " changed"
    elif field == "messages":
        record[field] = [{"role": "user", "content": "changed"}]
    elif field == "context":
        record[field] = {"changed": True}
    else:
        record[field] = "0" * 64
    with pytest.raises(ValueError):
        type(asset).model_validate(record)


@pytest.mark.asyncio
async def test_graph_submission_requires_both_original_and_committed_session_digests(admission):
    from src.runtime.framework_message_stages import (
        FrameworkMessageStageRecoveryRequired, FrameworkMessageStages, message_runtime_source_hash,
        message_source_manifest, validate_message_stage,
    )
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.session import ExecutionRequest
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred

    h = admission
    task = await selected(h)
    stages = FrameworkMessageStages(h.tasks)
    session = await h.store.get_session(h.session_id)
    manifest = message_source_manifest(session, h.binding, h.payload, modes=h.sessions._mode_registry.list())
    await stages.begin(task.runtime_owner, manifest)
    await stages.freeze_execution(task.runtime_owner, ExecutionRequest(
        turn_id=h.binding.turn_id, trace_id=task.trace_id, session_id=h.session_id,
        user_message=h.payload.content, normalized_input=h.payload.content,
        mode_key="default", model_key="primary", runtime_binding=h.binding))
    await stages.submit_runtime(task.runtime_owner)
    asset = prepared_graph_input(h.binding, task.trace_id)
    session.preferred_model = "primary"
    session.metadata["pending_turn"] = {}
    await h.store.save_session(session, turn_lease_token=task.lease_token)
    transition = {"before_sha256": manifest["runtime_source_sha256"],
        "after_sha256": message_runtime_source_hash(session, task.user_message_id)}
    assert transition["before_sha256"] != transition["after_sha256"]
    for key in transition:
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="submission source"):
            await stages.record_graph_input(task.runtime_owner, asset, submission_source={**transition, key: "0" * 64})
        assert "graph_input_asset" not in stages.get(task.id, h.session_id).source_manifest
    saved = await stages.record_graph_input(task.runtime_owner, asset, submission_source=transition)
    assert saved.schema_version == 65 and saved.source_manifest["submission_source"] == transition
    assert saved.source_manifest["runtime_source_sha256"] == transition["before_sha256"]
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_message_recovery import _require_frozen_sources

    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        current = h.tasks._lock_session(cur, h.session_id)
        assert _require_frozen_sources(cur, h.tasks, current, saved) is None
        cur.execute(f"UPDATE {h.settings.database.postgres_message_table} "
            "SET content='changed after graph submission' WHERE id=%s", (task.user_message_id,))
        assert cur.rowcount == 1
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="runtime sources changed"):
            _require_frozen_sources(cur, h.tasks, current, saved)
        conn.rollback()
    assert await stages.record_graph_input(task.runtime_owner, asset, submission_source=transition) == saved
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="submission source"):
        await stages.record_graph_input(task.runtime_owner, asset, submission_source=None)
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=64).require_message_stage_format(
            saved.model_dump(mode="json"))
    for changed in ("downgrade", "absent", "before"):
        record = saved.model_dump(mode="json")
        if changed == "downgrade":
            record["schema_version"] = 64
        elif changed == "absent":
            record["source_manifest"].pop("submission_source")
        else:
            record["source_manifest"]["submission_source"]["before_sha256"] = "0" * 64
        record["source_sha256"] = approval_value_hash(record["source_manifest"])
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="submission source"):
            validate_message_stage(record)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_projection_version", [None, 1, 2, 3])
async def test_runtime_submitted_stage_records_graph_asset_once(admission, tool_projection_version):
    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
    from src.schemas.framework_graph_input import graph_input_asset
    from src.schemas.session import ExecutionRequest

    h = admission
    task = await selected(h)
    stages = FrameworkMessageStages(h.tasks)
    session = await h.store.get_session(h.session_id)
    await stages.begin(task.runtime_owner, message_source_manifest(
        session, h.binding, h.payload, modes=h.sessions._mode_registry.list(),
    ))
    request = ExecutionRequest(
        turn_id=h.binding.turn_id, trace_id=task.trace_id, session_id=h.session_id,
        user_message=h.payload.content, normalized_input=h.payload.content,
        mode_key="default", model_key="primary", runtime_binding=h.binding,
    )
    await stages.freeze_execution(task.runtime_owner, request)
    await stages.submit_runtime(task.runtime_owner)
    if tool_projection_version is not None:
        from src.schemas.framework_graph_input import FrameworkProjectionIdentity, FrameworkRuntimePreparation

        identity = FrameworkProjectionIdentity(binding=h.binding, assistant_message_id="prepared-assistant",
            snapshot_id="prepared-snapshot", snapshot_version=1, snapshot_created_at=datetime(2026, 10, 27))
        preparation = FrameworkRuntimePreparation(identity=identity, initial_state={"session_id": h.session_id,
            "turn_id": h.binding.turn_id, "trace_id": task.trace_id, "selected_model_key": "primary",
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json"),
                "framework_tool_projection_version": tool_projection_version}})
    asset = graph_input_asset(
        session_id=h.session_id, turn_id=h.binding.turn_id, trace_id=task.trace_id,
        model_key="primary", checkpoint_namespace=h.binding.checkpoint_namespace,
        system_prompt="system", messages=[{"role": "user", "content": "inspect"}],
        framework_messages=[], context={"mode_key": "default"}, business_tool_keys=[],
        interrupt_tool_keys=[], feature_flags={"tool_projection_version": tool_projection_version} if tool_projection_version else {},
        runtime_preparation=preparation if tool_projection_version else None,
    )
    saved = await stages.record_graph_input(task.runtime_owner, asset)
    assert saved.phase == "runtime_submitted"
    assert saved.source_manifest["graph_input_asset"] == asset.model_dump(mode="json")
    if tool_projection_version is not None:
        from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
        from src.runtime.task_deferred import TaskDeferred

        expected_version = 12 + tool_projection_version
        assert saved.schema_version == asset.required_message_stage_version == expected_version
        FrameworkWorkerCapabilities("a" * 64, True).require_message_stage(saved.schema_version)
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=16).require_message_stage(17)
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=17).require_message_stage(18)
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=18).require_message_stage(19)
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=19).require_message_stage(20)
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=20).require_message_stage(21)
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=21).require_message_stage(22)
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=expected_version - 1).require_message_stage(saved.schema_version)
        from src.runtime.framework_message_stages import validate_message_stage, FrameworkMessageStageRecoveryRequired
        downgraded = saved.model_dump(mode="json")
        downgraded["schema_version"] = expected_version - 1
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="compatible message stage"):
            validate_message_stage(downgraded)
    assert await stages.record_graph_input(task.runtime_owner, asset) == saved
    changed = graph_input_asset(
        session_id=h.session_id, turn_id=h.binding.turn_id, trace_id=task.trace_id,
        model_key="primary", checkpoint_namespace=h.binding.checkpoint_namespace,
        system_prompt="changed", messages=[{"role": "user", "content": "inspect"}],
        framework_messages=[], context={"mode_key": "default"}, business_tool_keys=[],
        interrupt_tool_keys=[], feature_flags={},
    )
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    with pytest.raises(FrameworkMessageStageRecoveryRequired):
        await stages.record_graph_input(task.runtime_owner, changed)


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", [None, "snapshot", "session", "owner"])
async def test_framework_pause_resume_is_admitted_as_a_binding_preserving_v2_task(admission, tamper):
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
    from src.schemas.agent_task import AgentTaskCommandV2
    from src.schemas.framework_graph_input import FrameworkNativePause
    from src.schemas.session import ExecutionRequest, ResumeSessionRequest, SessionSnapshot, SessionStatus
    from tests.test_framework_message_stages import selected

    h = admission
    origin = await selected(h)
    stages = FrameworkMessageStages(h.tasks)
    session = await h.store.get_session(h.session_id)
    await stages.begin(origin.runtime_owner, message_source_manifest(
        session, h.binding, h.payload, modes=h.sessions._mode_registry.list(),
    ))
    execution = ExecutionRequest(
        turn_id=h.binding.turn_id, trace_id=origin.trace_id, session_id=h.session_id,
        user_message=h.payload.content, normalized_input=h.payload.content,
        mode_key="default", model_key="primary", runtime_binding=h.binding,
    )
    await stages.freeze_execution(origin.runtime_owner, execution)
    await stages.submit_runtime(origin.runtime_owner)

    pause = FrameworkNativePause(
        schema_version=1,
        protocol="enterprise_ai_qa_agent.framework_pause.v1",
        turn_id=h.binding.turn_id,
        boundary="after_model",
        reason="pause after the current operation",
        interrupt_id="interrupt-pause-admission",
        checkpoint_id="checkpoint-pause-admission",
        task_id="task-pause-admission",
        task_name="framework_pause.after_model",
        task_path=["framework_pause.after_model"],
        resume_value={"type": "framework_pause_resume", "turn_id": h.binding.turn_id},
    ).model_dump(mode="json")
    original = prepared_graph_input(
        h.binding,
        origin.trace_id,
        feature_flags={"framework_pause_version": 1},
        initial_state={
            "session_id": h.session_id,
            "turn_id": h.binding.turn_id,
            "trace_id": origin.trace_id,
            "selected_model_key": "primary",
            "user_message": h.payload.content,
            "context_bundle": {
                "runtime_binding": h.binding.model_dump(mode="json"),
                "framework_pause_version": 1,
            },
            "event_log": [],
        },
    )
    await stages.record_graph_input(origin.runtime_owner, original)
    paused_state = original.runtime_preparation.initial_state.copy()
    paused_state.update(
        pending_turn={"turn_id": h.binding.turn_id,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")},
            "native_pause": pause, "resume_at": "native_checkpoint"},
        model_response_summary={"native_pause": pause},
        termination_reason="paused",
        control_state="paused",
    )
    snapshot = SessionSnapshot(
        id="pause-snapshot-admission",
        session_id=h.session_id,
        version=1,
        stage="paused",
        created_at=datetime.now(timezone.utc),
        graph_state=paused_state,
    )
    await h.store.save_snapshot(h.session_id, snapshot)
    await h.tasks.finish(origin, status="paused", result_status="paused")
    await h.store.update_status_and_mutate_metadata(
        h.session_id,
        status=SessionStatus.paused,
        allowed_current_statuses={SessionStatus.running},
        mutate=lambda metadata, _status: metadata.update(pending_turn=paused_state["pending_turn"]),
    )

    command = AgentTaskCommandV2(
        task_id="manual-resume-v2-admission",
        operation="manual_resume",
        session_id=h.session_id,
        turn_id=h.binding.turn_id,
        request_id="manual-resume-v2-request",
        trace_id=origin.trace_id,
        runtime_binding=h.binding,
        parent_task_id=origin.id,
        reference_id=snapshot.id,
        project_id=origin.project_id,
    )
    resumed = await h.tasks.submit_resume(
        command,
        ResumeSessionRequest(reason="continue after pause", client_request_id="manual-resume-v2-request"),
        idempotency_key="manual-resume-v2-request",
    )
    repeated = await h.tasks.submit_resume(
        command,
        ResumeSessionRequest(reason="continue after pause", client_request_id="manual-resume-v2-request"),
        idempotency_key="manual-resume-v2-request",
    )
    from src.runtime.postgres_agent_task_store import AgentSubmissionConflict

    with pytest.raises(AgentSubmissionConflict, match="different input"):
        await h.tasks.submit_resume(
            command,
            ResumeSessionRequest(reason="changed resume intent", client_request_id="manual-resume-v2-request"),
            idempotency_key="manual-resume-v2-request",
        )

    assert resumed.operation == "manual_resume"
    assert repeated.id == resumed.id
    assert resumed.runtime_binding == h.binding
    assert resumed.parent_task_id == origin.id
    assert resumed.reference_id == snapshot.id
    from src.schemas.agent_task import FrameworkManualResumeTaskInput

    task_input = FrameworkManualResumeTaskInput.model_validate(
        (await h.tasks.get(resumed.id)).input
    )
    assert task_input.continuation.origin_task_id == origin.id
    assert task_input.continuation.predecessor_task_id == origin.id
    assert task_input.continuation.snapshot_id == snapshot.id
    assert task_input.continuation.native_pause == FrameworkNativePause.model_validate(pause)
    assert task_input.continuation.projection_identity.binding == h.binding
    assert task_input.continuation.projection_identity.snapshot_id != snapshot.id
    assert task_input.continuation.projection_identity.snapshot_version == snapshot.version + 1
    if tamper == "snapshot":
        await h.store.save_snapshot(h.session_id, snapshot.model_copy(update={"id": "newer-pause-snapshot",
            "version": snapshot.version + 1}))
    elif tamper == "session":
        await h.store.update_status_and_mutate_metadata(
            h.session_id,
            status=SessionStatus.idle,
            allowed_current_statuses={SessionStatus.paused},
            mutate=lambda metadata, _status: metadata,
        )
    elif tamper == "owner":
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.settings.database.postgres_agent_task_table}_runtime "
                "SET execution_state='interrupted' WHERE binding_id=%s", (h.binding.binding_id,))
    claimed = await h.tasks.claim(resumed.id, worker_id="pause-resume-worker", expected_binding=h.binding)
    if tamper is None:
        assert claimed.status == "claimed"
        assert claimed.runtime_owner.binding == h.binding
        assert claimed.runtime_owner.task_id == resumed.id
        assert claimed.runtime_owner.owner_epoch == origin.runtime_owner.owner_epoch + 1

        # Model a second durable pause after the first resume owner returns.
        # This exercises only the pause admission/claim boundary; it does not
        # stand in for a RuntimeService or native-checkpoint execution test.
        await h.tasks.finish(claimed, status="paused", result_status="paused")
        next_pause = FrameworkNativePause.model_validate({
            **pause,
            "interrupt_id": "interrupt-pause-admission-next",
            "checkpoint_id": "checkpoint-pause-admission-next",
            "task_id": "task-pause-admission-next",
        })
        next_pending = {
            "turn_id": h.binding.turn_id,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")},
            "native_pause": next_pause.model_dump(mode="json"),
            "resume_at": "native_checkpoint",
        }
        await h.store.save_snapshot(h.session_id, SessionSnapshot(
            id=task_input.continuation.projection_identity.snapshot_id,
            session_id=h.session_id,
            version=task_input.continuation.projection_identity.snapshot_version,
            stage="paused",
            created_at=task_input.continuation.projection_identity.snapshot_created_at,
            graph_state={
                **paused_state,
                "pending_turn": next_pending,
                "model_response_summary": {"native_pause": next_pause.model_dump(mode="json")},
            },
        ))
        await h.store.update_status_and_mutate_metadata(
            h.session_id,
            status=SessionStatus.paused,
            allowed_current_statuses={SessionStatus.paused},
            mutate=lambda metadata, _status: metadata.update(pending_turn=next_pending),
        )
        second_command = command.model_copy(update={
            "task_id": "manual-resume-v2-admission-next",
            "request_id": "manual-resume-v2-request-next",
            "parent_task_id": resumed.id,
            "reference_id": task_input.continuation.projection_identity.snapshot_id,
        })
        second = await h.tasks.submit_resume(
            second_command,
            ResumeSessionRequest(reason="continue after second pause", client_request_id="manual-resume-v2-request-next"),
            idempotency_key="manual-resume-v2-request-next",
        )
        second_input = FrameworkManualResumeTaskInput.model_validate((await h.tasks.get(second.id)).input)
        assert second.parent_task_id == resumed.id
        assert second_input.continuation.origin_task_id == origin.id
        assert second_input.continuation.predecessor_task_id == resumed.id
        assert second_input.continuation.snapshot_id == task_input.continuation.projection_identity.snapshot_id
        assert second_input.continuation.snapshot_version == task_input.continuation.projection_identity.snapshot_version
        assert second_input.continuation.native_pause == next_pause
        assert second_input.continuation.projection_identity.snapshot_version == second_input.continuation.snapshot_version + 1
        second_claim = await h.tasks.claim(second.id, worker_id="pause-resume-worker-next", expected_binding=h.binding)
        assert second_claim.status == "claimed"
        assert second_claim.runtime_owner.task_id == second.id
        assert second_claim.runtime_owner.owner_epoch == claimed.runtime_owner.owner_epoch + 1
    else:
        assert claimed.status == "recovery_required"
        assert claimed.runtime_owner is None
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT owner_epoch,task_id,execution_state FROM "
                f"{h.settings.database.postgres_agent_task_table}_runtime WHERE binding_id=%s",
                (h.binding.binding_id,))
            persisted_owner = cur.fetchone()
        assert persisted_owner["owner_epoch"] == origin.runtime_owner.owner_epoch
        assert persisted_owner["task_id"] == origin.id
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table} WHERE event_key=%s",
            (f"agent_turn:{resumed.id}",))
        envelope = cur.fetchone()["payload"]
    assert envelope["schema_version"] == 2
    assert envelope["runtime_binding"] == h.binding.model_dump(mode="json")
    assert envelope["operation"] == "manual_resume"


@pytest.mark.asyncio
@pytest.mark.parametrize("lose_projection_ack", [False, True, "asset_gap"])
async def test_manual_resume_owner_is_recorded_against_original_pause_stage(admission, monkeypatch, lose_projection_ack):
    import asyncio
    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
    from src.schemas.agent_task import AgentTaskCommandV2, FrameworkManualResumeTaskInput
    from src.schemas.framework_graph_input import FrameworkNativePause, FrameworkProjectionIdentity
    from src.schemas.session import ExecutionRequest, ResumeSessionRequest, SessionSnapshot, SessionStatus
    from tests.test_framework_message_stages import selected, stage

    h = admission
    origin = await selected(h)
    stages = FrameworkMessageStages(h.tasks)
    session = await h.store.get_session(h.session_id)
    await stages.begin(origin.runtime_owner, message_source_manifest(
        session, h.binding, h.payload, modes=h.sessions._mode_registry.list(),
    ))
    execution = ExecutionRequest(
        turn_id=h.binding.turn_id, trace_id=origin.trace_id, session_id=h.session_id,
        user_message=h.payload.content, normalized_input=h.payload.content,
        mode_key="default", model_key="primary", runtime_binding=h.binding,
    )
    await stages.freeze_execution(origin.runtime_owner, execution)
    await stages.submit_runtime(origin.runtime_owner)

    snapshot_id = "manual-resume-owner-pause-snapshot"
    snapshot_created_at = datetime.now(timezone.utc)
    identity = FrameworkProjectionIdentity(binding=h.binding, assistant_message_id="original-assistant",
        snapshot_id=snapshot_id, snapshot_version=1, snapshot_created_at=snapshot_created_at)
    pause = FrameworkNativePause(
        schema_version=1, protocol="enterprise_ai_qa_agent.framework_pause.v1",
        turn_id=h.binding.turn_id, boundary="after_model", reason="safe checkpoint",
        interrupt_id="manual-resume-owner-interrupt", checkpoint_id="manual-resume-owner-checkpoint",
        task_id="manual-resume-owner-native-task", task_name="framework_pause.after_model",
        task_path=["framework_pause.after_model"],
        resume_value={"type": "framework_pause_resume", "turn_id": h.binding.turn_id},
    )
    original = prepared_graph_input(h.binding, origin.trace_id, identity=identity,
        feature_flags={"framework_pause_version": 1}, initial_state={
            "session_id": h.session_id, "turn_id": h.binding.turn_id, "trace_id": origin.trace_id,
            "selected_model_key": "primary", "user_message": h.payload.content,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json"), "framework_pause_version": 1},
            "event_log": [],
            "tool_results": [], "pending_approvals": [],
        })
    await stages.record_graph_input(origin.runtime_owner, original)
    pending = {"turn_id": h.binding.turn_id,
        "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")},
        "native_pause": pause.model_dump(mode="json"), "resume_at": "native_checkpoint"}
    paused_state = {**original.runtime_preparation.initial_state, "pending_turn": pending,
        "model_response_summary": {"native_pause": pause.model_dump(mode="json")},
        "termination_reason": "paused", "control_state": "paused"}
    snapshot = SessionSnapshot(id=snapshot_id, session_id=h.session_id, version=1, stage="paused",
        created_at=snapshot_created_at, graph_state=paused_state)
    await h.store.save_snapshot(h.session_id, snapshot)
    await h.tasks.finish(origin, status="paused", result_status="paused")
    await h.store.update_status_and_mutate_metadata(h.session_id, status=SessionStatus.paused,
        allowed_current_statuses={SessionStatus.running}, mutate=lambda metadata, _status: metadata.update(pending_turn=pending))

    command = AgentTaskCommandV2(task_id="manual-resume-owner-task", operation="manual_resume",
        session_id=h.session_id, turn_id=h.binding.turn_id, request_id="manual-resume-owner-request",
        trace_id=origin.trace_id, runtime_binding=h.binding, parent_task_id=origin.id,
        reference_id=snapshot.id, project_id=origin.project_id)
    resumed = await h.tasks.submit_resume(command,
        ResumeSessionRequest(reason="continue from original pause", client_request_id=command.request_id),
        idempotency_key=command.request_id)
    claimed = await h.tasks.claim(resumed.id, worker_id="manual-resume-owner-worker", expected_binding=h.binding)
    assert claimed.status == "claimed"
    await h.tasks.begin(claimed, resource_id="manual-resume-resource", fencing_token=1)
    running = claimed

    task_input = FrameworkManualResumeTaskInput.model_validate((await h.tasks.get(resumed.id)).input)
    before = await stage(h, origin)
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
    from src.schemas.framework_graph_input import FrameworkPauseResumeIntent

    changed_intent = FrameworkPauseResumeIntent.model_validate({
        **task_input.continuation.model_dump(mode="json"), "snapshot_id": "foreign-pause-snapshot"})
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="running owner or request"):
        await stages.begin_pause_resume(running.runtime_owner, changed_intent)
    assert await stage(h, origin) == before

    saved = await stages.begin_pause_resume(running.runtime_owner, task_input.continuation)
    assert await stages.begin_pause_resume(running.runtime_owner, task_input.continuation) == saved

    assert saved.task_id == origin.id
    assert saved.pause_resumes[-1].task_id == resumed.id
    assert saved.pause_resumes[-1].predecessor_task_id == origin.id
    assert saved.pause_resumes[-1].owner_attempt_id == running.attempt_id
    assert saved.pause_resumes[-1].owner_epoch == running.runtime_owner.owner_epoch
    assert saved.pause_resumes[-1].intent == task_input.continuation
    assert saved.owner_attempt_id == running.attempt_id
    assert saved.owner_epoch == running.runtime_owner.owner_epoch
    assert saved.phase == "runtime_submitted"

    # A pause continuation needs its own original invocation preparation,
    # while retaining the initial graph topology byte-for-byte.
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.framework_message_stages import validate_message_stage
    from src.runtime.task_deferred import TaskDeferred
    from src.schemas.framework_approval import approval_value_hash

    resume_state = deepcopy(original.runtime_preparation.initial_state)
    resume_state["event_log"] = [{"type": "turn.resumed", "payload": {
        "snapshot_id": snapshot.id, "checkpoint_id": pause.checkpoint_id,
        "interrupt_id": pause.interrupt_id, "resume_at": "native_checkpoint"}}]
    invocation = prepared_graph_input(h.binding, origin.trace_id,
        identity=task_input.continuation.projection_identity, initial_state=resume_state,
        feature_flags=original.feature_flags, context=original.context)
    resume_material = {"task_id": running.id, "attempt_id": running.attempt_id,
        "owner_epoch": running.runtime_owner.owner_epoch,
        "graph_input_asset": invocation.model_dump(mode="json")}
    prepared_stage = saved.model_dump(mode="json")
    prepared_stage["schema_version"] = 36
    prepared_stage["source_manifest"]["pause_resume_graph_inputs"] = {running.id: resume_material}
    prepared_stage["source_sha256"] = approval_value_hash(prepared_stage["source_manifest"])
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=35).require_message_stage_format(prepared_stage)
    reader = FrameworkWorkerCapabilities("a" * 64, True)
    assert reader.require_message_stage_format(prepared_stage).schema_version == 36
    assert validate_message_stage(prepared_stage).source_manifest["graph_input_asset"] == original.model_dump(mode="json")
    for changed in ("version", "attempt", "identity", "topology", "boundary"):
        malformed = deepcopy(prepared_stage)
        material = malformed["source_manifest"]["pause_resume_graph_inputs"][running.id]
        graph = material["graph_input_asset"]
        if changed == "version":
            malformed["schema_version"] = 35
        elif changed == "attempt":
            material["attempt_id"] = "foreign-attempt"
        elif changed == "identity":
            graph["runtime_preparation"]["identity"]["assistant_message_id"] = "foreign-assistant"
        elif changed == "topology":
            graph["system_prompt"] = "foreign-topology"
        else:
            graph["runtime_preparation"]["initial_state"]["event_log"][-1]["payload"]["interrupt_id"] = "foreign-pause"
        graph["asset_sha256"] = approval_value_hash({key: value for key, value in graph.items() if key != "asset_sha256"})
        malformed["source_sha256"] = approval_value_hash(malformed["source_manifest"])
        with pytest.raises(FrameworkMessageStageRecoveryRequired):
            validate_message_stage(malformed)
    assert await stage(h, origin) == saved

    frozen = await stages.record_pause_resume_graph_input(running.runtime_owner, invocation.model_dump(mode="json"))
    assert frozen.model_dump(mode="json") == resume_material
    persisted_preparation = await stage(h, origin)
    assert persisted_preparation.schema_version == 36
    assert persisted_preparation.source_manifest["pause_resume_graph_inputs"][running.id] == resume_material
    assert await stages.record_pause_resume_graph_input(running.runtime_owner, invocation.model_dump(mode="json")) == frozen
    changed = deepcopy(invocation.model_dump(mode="json"))
    changed["runtime_preparation"]["initial_state"]["event_log"][-1]["payload"]["resume_reason"] = "changed on replay"
    changed["asset_sha256"] = approval_value_hash({key: value for key, value in changed.items() if key != "asset_sha256"})
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="immutable"):
        await stages.record_pause_resume_graph_input(running.runtime_owner, changed)
    assert await stage(h, origin) == persisted_preparation

    if lose_projection_ack == "asset_gap":
        from tests.test_framework_partial_projection_recovery import expire
        from src.runtime.framework_message_recovery import FrameworkMessageRecovery
        from src.runtime.framework_runtime_results import _prepared_graph_input
        from src.schemas.runtime_binding import RuntimeCheckpointSource

        task_record = (await h.tasks.get(resumed.id)).model_dump(mode="json")
        task_record["input_payload"] = task_record.pop("input")
        selected_preparation = _prepared_graph_input(persisted_preparation, task_record)
        assert selected_preparation.model_dump(mode="json") == invocation.model_dump(mode="json")
        from src.infrastructure.postgres_runtime import postgres_connect
        from src.runtime.framework_message_result_reader import read_message_originals
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            originals = read_message_originals(cur, h.tasks, h.binding, resumed.id, allow_unsealed=True)
        assert originals[0].model_dump(mode="json") == invocation.model_dump(mode="json")
        without_preparation = persisted_preparation.model_copy(update={
            "source_manifest": {key: value for key, value in persisted_preparation.source_manifest.items()
                if key != "pause_resume_graph_inputs"},
        })
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="pause invocation preparation"):
            _prepared_graph_input(without_preparation, task_record)
        await expire(h, running)
        source = await asyncio.to_thread(FrameworkMessageRecovery(h.tasks)._ensure, resumed.id,
            inspect_original=True)
        assert isinstance(source, RuntimeCheckpointSource)
        assert (source.task_id, source.attempt_id, source.owner_epoch) == (
            resumed.id, running.attempt_id, running.runtime_owner.owner_epoch)
        assert "runtime_result_asset" not in (await stage(h, origin)).source_manifest
        return

    from src.application.runtime.runtime_service import RuntimeTurnResult
    from src.runtime.execution_context import framework_owner_scope
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults

    projection = task_input.continuation.projection_identity
    context = {"runtime_binding": h.binding.model_dump(mode="json")}
    result_state = {
        "turn_id": h.binding.turn_id, "trace_id": origin.trace_id,
        "user_message": h.payload.content, "context_bundle": context,
        "selected_agent_key": "default", "selected_agent_name": "Default",
        "selected_model_key": "primary", "selected_model_name": "Primary",
        "control_state": "completed", "termination_reason": "completed",
        "model_response_summary": {},
    }
    runtime_result = RuntimeTurnResult(
        output_text="resumed output", events=[], tool_messages=[], approvals=[], pending_turn={},
        snapshot=SessionSnapshot(id=projection.snapshot_id, session_id=h.session_id,
            version=projection.snapshot_version, stage="completed", created_at=projection.snapshot_created_at,
            graph_state={"turn_id": h.binding.turn_id, "context_bundle": context,
                "control_state": "completed", "termination_reason": "completed"}),
        state=result_state,
    )
    with framework_owner_scope(running.runtime_owner):
        asset = await FrameworkRuntimeResults(h.tasks).freeze(running.runtime_owner,
            runtime_result=runtime_result, assistant_message_id=projection.assistant_message_id,
            user_message=h.payload.content, verification_results=[])
    assert asset.task_id == resumed.id
    assert asset.assistant_message_id == projection.assistant_message_id
    assert asset.runtime_result.snapshot.id == projection.snapshot_id
    # Reader-first deployment: this prospective finalizer proof must keep
    # the pause producer's result identity and be deferred by stage34 readers.
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred
    from src.runtime.framework_message_stages import validate_message_stage

    pending_stage = await stage(h, origin)
    prospective = pending_stage.model_dump(mode="json")
    prospective["schema_version"] = max(35, pending_stage.schema_version)
    prospective["recoveries"] = [{
        "task_id": "future-pause-finalizer", "predecessor_task_id": running.id,
        "predecessor_attempt_id": running.attempt_id, "predecessor_owner_epoch": running.runtime_owner.owner_epoch,
        "budget_sha256": "a" * 64, "admitted_at": datetime.now(timezone.utc).isoformat(),
        "resume_phase": "pause_finalizing", "source_sha256": asset.source_sha256,
        "execution_sha256": asset.execution_sha256, "model_calls_sha256": asset.model_calls_sha256,
        "result_reference": asset.runtime_result.snapshot.id, "result_sha256": asset.asset_sha256,
    }]
    reader = FrameworkWorkerCapabilities("a" * 64, True)
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=34).require_message_stage_format(prospective)
    assert reader.require_message_stage_format(prospective).recoveries[-1].resume_phase == "pause_finalizing"
    assert validate_message_stage(prospective).recoveries[-1].result_sha256 == asset.asset_sha256
    for field, value in (("schema_version", 34), ("result_reference", "foreign-result"),
        ("result_sha256", "0" * 64), ("predecessor_attempt_id", "foreign-attempt")):
        changed = deepcopy(prospective)
        if field == "schema_version":
            changed[field] = value
        else:
            changed["recoveries"][-1][field] = value
        with pytest.raises(FrameworkMessageStageRecoveryRequired):
            validate_message_stage(changed)
    assert await stage(h, origin) == pending_stage
    assert not any(item.operation == "message_recover" for item in await h.tasks.list_session(h.session_id))
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="waiting_approval"):
        await h.tasks.finish(running, status="completed", result_status="completed")
    assert (await h.tasks.get(resumed.id)).status == "running"
    import asyncio
    from contextlib import suppress

    async def resume_turn(_session, _snapshot, **_kwargs):
        return runtime_result

    monkeypatch.setattr(h.sessions._runtime_service, "resume_turn", resume_turn)
    if lose_projection_ack:
        original_ack = FrameworkMessageStages.projected_pause_resume

        async def reject_ack(*_args, **_kwargs):
            raise RuntimeError("controlled-pause-ack-loss")

        monkeypatch.setattr(FrameworkMessageStages, "projected_pause_resume", reject_ack)
    ownership_monitor = asyncio.create_task(asyncio.Event().wait())
    try:
        if lose_projection_ack:
            with pytest.raises(RuntimeError, match="controlled-pause-ack-loss"):
                await h.sessions.execute_claimed_resume(running, ownership_monitor=ownership_monitor)
            committed_stage = await stage(h, origin)
            assert committed_stage.phase == "runtime_submitted"
            assert "application_projection_commit" in committed_stage.source_manifest
            messages_before = (await h.store.get_session(h.session_id)).messages
            events_before = await h.store.list_events(h.session_id, limit=1000)

            async def cannot_reexecute(*_args, **_kwargs):
                raise AssertionError("committed pause resume must not re-enter Runtime or finalizer")

            monkeypatch.setattr(h.sessions._runtime_service, "resume_turn", cannot_reexecute)
            monkeypatch.setattr(h.sessions, "_finalize_runtime_result", cannot_reexecute)
            monkeypatch.setattr(FrameworkMessageStages, "projected_pause_resume", original_ack)
        response = await h.sessions.execute_claimed_resume(running, ownership_monitor=ownership_monitor)
        if lose_projection_ack:
            assert (await h.store.get_session(h.session_id)).messages == messages_before
            assert await h.store.list_events(h.session_id, limit=1000) == events_before
    finally:
        ownership_monitor.cancel()
        with suppress(asyncio.CancelledError):
            await ownership_monitor
    assert response.session.status == SessionStatus.completed
    saved = stages.get(origin.id, h.session_id, include_continuations=True)
    assert saved.source_manifest["runtime_result_asset"]["task_id"] == resumed.id
    assert "application_projection_commit" in saved.source_manifest
    assert saved.phase == "projected" and saved.result_reference == response.output.id

    async def should_not_resume(*_args, **_kwargs):
        raise AssertionError("projected pause resume must not invoke the graph again")

    monkeypatch.setattr(h.sessions._runtime_service, "resume_turn", should_not_resume)
    assert await h.tasks.renew_framework_execution(
        running, h.settings.orchestration.turn_execution_lease_seconds)
    replay_monitor = asyncio.create_task(asyncio.Event().wait())
    try:
        replay = await h.sessions.execute_claimed_resume(running, ownership_monitor=replay_monitor)
    finally:
        replay_monitor.cancel()
        with suppress(asyncio.CancelledError):
            await replay_monitor
    assert replay.output.id == response.output.id
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="completed result"):
        await h.tasks.finish(running, status="completed", result_status="waiting_approval")
    assert (await h.tasks.get(running.id)).status == "running"
    await h.tasks.finish(running, status="completed", result_status="completed")
    assert (await h.tasks.get(resumed.id)).status == "completed"



@pytest.mark.asyncio
async def test_manual_resume_waiting_approval_can_settle_without_application_projection(admission):
    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
    from src.schemas.agent_task import AgentTaskCommandV2, FrameworkManualResumeTaskInput
    from src.schemas.framework_graph_input import FrameworkNativePause, FrameworkProjectionIdentity
    from src.schemas.session import ExecutionRequest, ResumeSessionRequest, SessionSnapshot, SessionStatus
    from tests.test_framework_message_stages import selected

    h = admission
    origin = await selected(h)
    stages = FrameworkMessageStages(h.tasks)
    session = await h.store.get_session(h.session_id)
    await stages.begin(origin.runtime_owner, message_source_manifest(
        session, h.binding, h.payload, modes=h.sessions._mode_registry.list(),
    ))
    execution = ExecutionRequest(
        turn_id=h.binding.turn_id, trace_id=origin.trace_id, session_id=h.session_id,
        user_message=h.payload.content, normalized_input=h.payload.content,
        mode_key="default", model_key="primary", runtime_binding=h.binding,
    )
    await stages.freeze_execution(origin.runtime_owner, execution)
    await stages.submit_runtime(origin.runtime_owner)

    snapshot_id = "manual-resume-waiting-approval-snapshot"
    snapshot_created_at = datetime.now(timezone.utc)
    identity = FrameworkProjectionIdentity(binding=h.binding, assistant_message_id="waiting-approval-assistant",
        snapshot_id=snapshot_id, snapshot_version=1, snapshot_created_at=snapshot_created_at)
    original = prepared_graph_input(h.binding, origin.trace_id, identity=identity,
        feature_flags={"framework_pause_version": 1}, initial_state={
            "session_id": h.session_id, "turn_id": h.binding.turn_id, "trace_id": origin.trace_id,
            "selected_model_key": "primary", "user_message": h.payload.content,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json"), "framework_pause_version": 1},
            "event_log": [],
        })
    await stages.record_graph_input(origin.runtime_owner, original)
    pause = FrameworkNativePause(
        schema_version=1, protocol="enterprise_ai_qa_agent.framework_pause.v1",
        turn_id=h.binding.turn_id, boundary="after_model", reason="safe checkpoint",
        interrupt_id="manual-resume-waiting-approval-interrupt", checkpoint_id="manual-resume-waiting-approval-checkpoint",
        task_id="manual-resume-waiting-approval-native-task", task_name="framework_pause.after_model",
        task_path=["framework_pause.after_model"],
        resume_value={"type": "framework_pause_resume", "turn_id": h.binding.turn_id},
    )
    pending = {"turn_id": h.binding.turn_id,
        "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")},
        "native_pause": pause.model_dump(mode="json"), "resume_at": "native_checkpoint"}
    paused_state = {**original.runtime_preparation.initial_state, "pending_turn": pending,
        "model_response_summary": {"native_pause": pause.model_dump(mode="json")},
        "termination_reason": "paused", "control_state": "paused"}
    snapshot = SessionSnapshot(id=snapshot_id, session_id=h.session_id, version=1, stage="paused",
        created_at=snapshot_created_at, graph_state=paused_state)
    await h.store.save_snapshot(h.session_id, snapshot)
    await h.tasks.finish(origin, status="paused", result_status="paused")
    await h.store.update_status_and_mutate_metadata(h.session_id, status=SessionStatus.paused,
        allowed_current_statuses={SessionStatus.running},
        mutate=lambda metadata, _status: metadata.update(pending_turn=pending))

    command = AgentTaskCommandV2(task_id="manual-resume-waiting-approval-task", operation="manual_resume",
        session_id=h.session_id, turn_id=h.binding.turn_id, request_id="manual-resume-waiting-approval-request",
        trace_id=origin.trace_id, runtime_binding=h.binding, parent_task_id=origin.id,
        reference_id=snapshot.id, project_id=origin.project_id)
    resumed = await h.tasks.submit_resume(command,
        ResumeSessionRequest(reason="continue to approval", client_request_id=command.request_id),
        idempotency_key=command.request_id)
    claimed = await h.tasks.claim(resumed.id, worker_id="manual-resume-waiting-approval-worker", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="manual-resume-waiting-approval-resource", fencing_token=1)
    running = claimed
    task_input = FrameworkManualResumeTaskInput.model_validate(running.input)
    await stages.begin_pause_resume(running.runtime_owner, task_input.continuation)
    await h.store.update_status_and_mutate_metadata(
        h.session_id, status=SessionStatus.waiting_approval,
        allowed_current_statuses={SessionStatus.running}, turn_lease_token=running.lease_token,
        mutate=lambda metadata, _status: metadata.update(
            pending_turn=pending,
            control={"control_state": "waiting_approval", "is_interrupted": False, "is_resumable": True},
        ),
    )

    await h.tasks.finish(running, status="completed", result_status="waiting_approval")
    settled = await h.tasks.get(running.id)
    assert settled.status == "completed" and settled.result_status == "waiting_approval"
    assert (await h.store.get_session(h.session_id)).status == SessionStatus.waiting_approval
    saved = stages.get(origin.id, h.session_id, include_continuations=True)
    assert saved.phase == "runtime_submitted"


@pytest.mark.asyncio
@pytest.mark.parametrize("ack_window", ["projected", "commit_before_ack", "admission_rollback", "missing_commit", "corrupt_commit",
    "asset_before_commit", "asset_before_commit_retry", "asset_foreign_pause", "asset_no_result", "asset_pending_drift"])
async def test_manual_resume_projected_owner_loss_admits_settlement_successor(admission, monkeypatch, ack_window):
    """A frozen pause result grants finalization; only its commit grants settlement."""
    import asyncio
    from contextlib import suppress

    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
    from src.schemas.agent_task import AgentTaskCommandV2, FrameworkManualResumeTaskInput
    from src.schemas.framework_graph_input import FrameworkNativePause, FrameworkProjectionIdentity
    from src.schemas.session import ExecutionRequest, ResumeSessionRequest, SessionSnapshot, SessionStatus
    from tests.test_framework_partial_projection_recovery import expire
    from tests.test_framework_message_stages import stage, selected

    h = admission
    origin = await selected(h)
    stages = FrameworkMessageStages(h.tasks)
    session = await h.store.get_session(h.session_id)
    await stages.begin(origin.runtime_owner, message_source_manifest(
        session, h.binding, h.payload, modes=h.sessions._mode_registry.list(),
    ))
    execution = ExecutionRequest(
        turn_id=h.binding.turn_id, trace_id=origin.trace_id, session_id=h.session_id,
        user_message=h.payload.content, normalized_input=h.payload.content,
        mode_key="default", model_key="primary", runtime_binding=h.binding,
    )
    await stages.freeze_execution(origin.runtime_owner, execution)
    await stages.submit_runtime(origin.runtime_owner)

    snapshot_id = "manual-resume-owner-loss-snapshot"
    snapshot_created_at = datetime.now(timezone.utc)
    identity = FrameworkProjectionIdentity(binding=h.binding, assistant_message_id="owner-loss-assistant",
        snapshot_id=snapshot_id, snapshot_version=1, snapshot_created_at=snapshot_created_at)
    original = prepared_graph_input(h.binding, origin.trace_id, identity=identity,
        feature_flags={"framework_pause_version": 1}, initial_state={
            "session_id": h.session_id, "turn_id": h.binding.turn_id, "trace_id": origin.trace_id,
            "selected_model_key": "primary", "user_message": h.payload.content,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json"), "framework_pause_version": 1},
            "event_log": [],
        })
    await stages.record_graph_input(origin.runtime_owner, original)
    pause = FrameworkNativePause(
        schema_version=1, protocol="enterprise_ai_qa_agent.framework_pause.v1",
        turn_id=h.binding.turn_id, boundary="after_model", reason="safe checkpoint",
        interrupt_id="manual-resume-owner-loss-interrupt", checkpoint_id="manual-resume-owner-loss-checkpoint",
        task_id="manual-resume-owner-loss-native-task", task_name="framework_pause.after_model",
        task_path=["framework_pause.after_model"],
        resume_value={"type": "framework_pause_resume", "turn_id": h.binding.turn_id},
    )
    pending = {"turn_id": h.binding.turn_id,
        "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")},
        "native_pause": pause.model_dump(mode="json"), "resume_at": "native_checkpoint"}
    paused_state = {**original.runtime_preparation.initial_state, "pending_turn": pending,
        "model_response_summary": {"native_pause": pause.model_dump(mode="json")},
        "termination_reason": "paused", "control_state": "paused"}
    await h.store.save_snapshot(h.session_id, SessionSnapshot(id=snapshot_id, session_id=h.session_id,
        version=1, stage="paused", created_at=snapshot_created_at, graph_state=paused_state))
    await h.tasks.finish(origin, status="paused", result_status="paused")
    await h.store.update_status_and_mutate_metadata(h.session_id, status=SessionStatus.paused,
        allowed_current_statuses={SessionStatus.running}, mutate=lambda metadata, _status: metadata.update(pending_turn=pending))

    command = AgentTaskCommandV2(task_id="manual-resume-owner-loss-task", operation="manual_resume",
        session_id=h.session_id, turn_id=h.binding.turn_id, request_id="manual-resume-owner-loss-request",
        trace_id=origin.trace_id, runtime_binding=h.binding, parent_task_id=origin.id,
        reference_id=snapshot_id, project_id=origin.project_id)
    resumed = await h.tasks.submit_resume(command,
        ResumeSessionRequest(reason="continue from original pause", client_request_id=command.request_id),
        idempotency_key=command.request_id)
    claimed = await h.tasks.claim(resumed.id, worker_id="manual-resume-owner-loss-worker", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="manual-resume-owner-loss-resource", fencing_token=1)
    task_input = FrameworkManualResumeTaskInput.model_validate(claimed.input)
    running = claimed
    await stages.begin_pause_resume(running.runtime_owner, task_input.continuation)
    projection = task_input.continuation.projection_identity
    resume_state = deepcopy(original.runtime_preparation.initial_state)
    resume_state["event_log"] = [{"type": "turn.resumed", "payload": {
        "snapshot_id": snapshot_id, "checkpoint_id": pause.checkpoint_id,
        "interrupt_id": pause.interrupt_id, "resume_at": "native_checkpoint"}}]
    invocation = prepared_graph_input(h.binding, origin.trace_id,
        identity=projection, initial_state=resume_state,
        feature_flags=original.feature_flags, context=original.context)
    await stages.record_pause_resume_graph_input(running.runtime_owner, invocation.model_dump(mode="json"))

    from src.application.runtime.runtime_service import RuntimeTurnResult

    context = {"runtime_binding": h.binding.model_dump(mode="json")}
    result_state = {
        "turn_id": h.binding.turn_id, "trace_id": origin.trace_id,
        "user_message": h.payload.content, "context_bundle": context,
        "selected_agent_key": "default", "selected_agent_name": "Default",
        "selected_model_key": "primary", "selected_model_name": "Primary",
        "control_state": "completed", "termination_reason": "completed", "model_response_summary": {},
    }
    runtime_result = RuntimeTurnResult(
        output_text="owner-loss resumed output", events=[], tool_messages=[], approvals=[], pending_turn={},
        snapshot=SessionSnapshot(id=projection.snapshot_id, session_id=h.session_id, version=projection.snapshot_version, stage="completed",
            created_at=projection.snapshot_created_at, graph_state={"turn_id": h.binding.turn_id, "context_bundle": context,
                "control_state": "completed", "termination_reason": "completed"}),
        state=result_state,
    )
    from src.runtime.execution_context import framework_owner_scope
    from src.runtime.framework_runtime_results import FrameworkRuntimeResults

    with framework_owner_scope(running.runtime_owner):
        asset = await FrameworkRuntimeResults(h.tasks).freeze(running.runtime_owner,
            runtime_result=runtime_result, assistant_message_id=projection.assistant_message_id,
            user_message=h.payload.content, verification_results=[])
    assert asset.task_id == resumed.id

    if ack_window.startswith("asset_"):
        from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
        from src.runtime.task_deferred import TaskDeferred

        frozen_asset = (await stage(h, origin)).source_manifest["runtime_result_asset"]
        terminal = await expire(h, running)
        if ack_window == "asset_foreign_pause":
            def change_pause(metadata):
                metadata["pending_turn"]["native_pause"]["interrupt_id"] = "foreign-interrupt"

            await h.store.mutate_metadata(h.session_id, change_pause)
        if ack_window == "asset_no_result":
            import json
            from src.infrastructure.postgres_runtime import postgres_connect
            from src.schemas.framework_approval import approval_value_hash

            raw = (await stage(h, origin)).model_dump(mode="json")
            raw["source_manifest"].pop("runtime_result_asset")
            raw["source_sha256"] = approval_value_hash(raw["source_manifest"])
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"UPDATE {stages._table} SET record=%s::jsonb WHERE task_id=%s", (json.dumps(raw), origin.id))
        if ack_window in {"asset_foreign_pause", "asset_no_result"}:
            before = await stage(h, origin)
            assert await h.tasks.ensure_framework_message_recovery(running.id) is None
            assert await stage(h, origin) == before
            assert not any(item.operation == "message_recover" for item in await h.tasks.list_session(h.session_id))
            assert await h.tasks.get(running.id) == terminal
            return
        successor = await h.tasks.ensure_framework_message_recovery(running.id)
        assert successor is not None, "frozen pause result needs finalization-only recovery"
        admitted = await stage(h, successor)
        assert admitted.schema_version == 36
        assert admitted.recoveries[-1].resume_phase == "pause_finalizing"
        assert admitted.source_manifest["runtime_result_asset"] == frozen_asset
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            await h.tasks.claim(successor.id, worker_id="old-pause-finalizer", expected_binding=h.binding,
                framework_capabilities=FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=34))
        if ack_window == "asset_pending_drift":
            def change_after_admission(metadata):
                metadata["pending_turn"]["native_pause"]["interrupt_id"] = "changed-after-admission"

            await h.store.mutate_metadata(h.session_id, change_after_admission)
            rejected = await h.tasks.claim(successor.id, worker_id="pause-drift-reader", expected_binding=h.binding)
            assert rejected.status == "recovery_required" and rejected.error_code == "framework_message_recovery_changed"
            assert rejected.attempt_id is None
            assert await stage(h, successor) == admitted
            assert await h.tasks.get(running.id) == terminal
            return

        async def cannot_run(*_args, **_kwargs):
            raise AssertionError("pause finalizer cannot invoke Runtime")

        monkeypatch.setattr(h.sessions._runtime_service, "execute_turn", cannot_run)
        monkeypatch.setattr(h.sessions._runtime_service, "resume_turn", cannot_run)
        actual_finalizer = h.sessions._finalize_runtime_result
        finalizer_calls = []

        async def record_finalizer(**kwargs):
            finalizer_calls.append(kwargs["projection_asset"].asset_sha256)
            return await actual_finalizer(**kwargs)

        monkeypatch.setattr(h.sessions, "_finalize_runtime_result", record_finalizer)
        replacement = await h.tasks.claim(successor.id, worker_id="pause-finalizer", expected_binding=h.binding)
        assert replacement.status == "claimed"
        await h.tasks.begin(replacement, resource_id="pause-finalization-resource", fencing_token=2)
        first_successor_id = successor.id
        expired_finalizer = None
        if ack_window == "asset_before_commit_retry":
            expired_finalizer = await expire(h, replacement)
            successor = await h.tasks.ensure_framework_message_recovery(replacement.id)
            assert successor is not None and successor.parent_task_id == replacement.id
            replacement = await h.tasks.claim(successor.id, worker_id="pause-finalizer-retry", expected_binding=h.binding)
            assert replacement.status == "claimed"
            await h.tasks.begin(replacement, resource_id="pause-finalization-retry-resource", fencing_token=3)
        monitor = asyncio.create_task(asyncio.Event().wait())
        try:
            response = await h.sessions.execute_claimed_message(replacement, ownership_monitor=monitor)
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        await h.tasks.finish(replacement, status="completed", result_status="completed")
        assert response.output.id == projection.assistant_message_id
        assert response.output.content == runtime_result.output_text
        assert finalizer_calls == [asset.asset_sha256]
        assert (await h.store.get_session(h.session_id)).status == SessionStatus.completed
        assert await h.tasks.get(running.id) == terminal
        assert await h.tasks.ensure_framework_message_recovery(running.id) == await h.tasks.get(first_successor_id)
        if expired_finalizer is not None:
            assert await h.tasks.get(first_successor_id) == expired_finalizer
        final_stage = await stage(h, successor)
        assert final_stage.phase == "projected"
        assert final_stage.source_manifest["runtime_result_asset"] == frozen_asset
        return

    async def resume_turn(_session, _snapshot, **_kwargs):
        return runtime_result

    monkeypatch.setattr(h.sessions._runtime_service, "resume_turn", resume_turn)
    if ack_window != "projected":
        async def omit_ack(_stages, *_args):
            return None

        monkeypatch.setattr(FrameworkMessageStages, "projected_pause_resume", omit_ack)
    ownership_monitor = asyncio.create_task(asyncio.Event().wait())
    try:
        response = await h.sessions.execute_claimed_resume(running, ownership_monitor=ownership_monitor)
    finally:
        ownership_monitor.cancel()
        with suppress(asyncio.CancelledError):
            await ownership_monitor
    saved = await stage(h, origin)
    if ack_window == "projected":
        assert saved.phase == "projected" and saved.result_reference == response.output.id
    else:
        assert saved.phase == "runtime_submitted" and saved.result_reference is None
    commit_before = saved.source_manifest["application_projection_commit"]
    messages_before = (await h.store.get_session(h.session_id)).messages
    events_before = await h.store.list_events(h.session_id, limit=1000)

    async def cannot_execute(*_args, **_kwargs):
        raise AssertionError("settlement successor cannot enter Runtime or finalizer")

    monkeypatch.setattr(h.sessions._runtime_service, "resume_turn", cannot_execute)
    monkeypatch.setattr(h.sessions, "_finalize_runtime_result", cannot_execute)
    terminal = await expire(h, running)
    assert terminal.status == "recovery_required" and terminal.error_code == "execution_owner_expired"
    if ack_window in {"missing_commit", "corrupt_commit"}:
        import json
        from src.infrastructure.postgres_runtime import postgres_connect
        from src.schemas.framework_approval import approval_value_hash

        invalid = saved.model_dump(mode="json")
        if ack_window == "missing_commit":
            invalid["source_manifest"].pop("application_projection_commit")
        else:
            invalid["source_manifest"]["application_projection_commit"]["snapshot_sha256"] = "0" * 64
        invalid["source_sha256"] = approval_value_hash(invalid["source_manifest"])
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {stages._table} SET record=%s::jsonb WHERE task_id=%s",
                (json.dumps(invalid), origin.id))
        assert await h.tasks.ensure_framework_message_recovery(running.id) is None
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT record FROM {stages._table} WHERE task_id=%s", (origin.id,))
            assert cur.fetchone()["record"] == invalid
        assert await h.tasks.get(running.id) == terminal
        assert not any(item.operation == "message_recover" for item in await h.tasks.list_session(h.session_id))
        return
    if ack_window == "admission_rollback":
        original_event = h.tasks._event

        def fail_publication(*_args, **_kwargs):
            raise RuntimeError("controlled-settlement-publication-failure")

        monkeypatch.setattr(h.tasks, "_event", fail_publication)
        with pytest.raises(RuntimeError, match="controlled-settlement-publication-failure"):
            await h.tasks.ensure_framework_message_recovery(running.id)
        assert await stage(h, origin) == saved
        assert not any(item.operation == "message_recover" for item in await h.tasks.list_session(h.session_id))
        monkeypatch.setattr(h.tasks, "_event", original_event)
    from src.infrastructure.redis_task_queue import QueuedTask
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from tests.test_framework_message_recovery import outbox
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities("a" * 64, True))
    await h.dispatcher.handle_v2(QueuedTask("manual-resume-owner-loss-redelivery", outbox(h, running.id)["payload"]),
        worker_id="manual-resume-owner-loss-recovery")
    assert await h.tasks.get(running.id) == terminal
    successor = next(item for item in await h.tasks.list_session(h.session_id)
        if item.operation == "message_recover" and item.parent_task_id == running.id)
    assert successor is not None
    assert successor.operation == "message_recover" and successor.parent_task_id == running.id
    assert await h.tasks.ensure_framework_message_recovery(running.id) == successor
    saved_successor_stage = await stage(h, successor)
    assert saved_successor_stage.phase == "projected"
    assert saved_successor_stage.recoveries[-1].resume_phase == "settlement_only"
    assert saved_successor_stage.recoveries[-1].predecessor_task_id == running.id
    from src.runtime.task_deferred import TaskDeferred
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        await h.tasks.claim(successor.id, worker_id="old-settlement-reader", expected_binding=h.binding,
            framework_capabilities=FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=33))
    assert await h.tasks.get(successor.id) == successor

    settlement_claim = await h.tasks.claim(successor.id, worker_id="manual-resume-settlement-worker",
        expected_binding=h.binding)
    await h.tasks.begin(settlement_claim, resource_id="manual-resume-settlement-resource", fencing_token=2)
    first_settlement_terminal = await expire(h, settlement_claim)
    second = await h.tasks.ensure_framework_message_recovery(settlement_claim.id)
    assert second is not None and second.parent_task_id == settlement_claim.id
    second_claim = await h.tasks.claim(second.id, worker_id="manual-resume-settlement-retry",
        expected_binding=h.binding)
    await h.tasks.begin(second_claim, resource_id="manual-resume-settlement-retry-resource", fencing_token=3)
    await h.tasks.finish(second_claim, status="completed", result_status="completed")
    assert (await h.tasks.get(second.id)).status == "completed"
    assert await h.tasks.get(settlement_claim.id) == first_settlement_terminal
    assert await h.tasks.get(running.id) == terminal
    final_stage = await stage(h, second)
    assert final_stage.phase == "projected" and final_stage.result_reference == saved_successor_stage.result_reference
    assert final_stage.recoveries[-1].predecessor_task_id == settlement_claim.id
    assert final_stage.recoveries[-1].resume_phase == "settlement_only"
    assert final_stage.source_manifest["application_projection_commit"] == commit_before
    expected_messages = deepcopy(messages_before)
    # Task finish advances the original user delivery marker. All other
    # message fields, including the resumed assistant, must remain exact.
    original_user = next(message for message in expected_messages if message.id == origin.user_message_id)
    original_user.metadata["delivery_status"] = "completed"
    assert (await h.store.get_session(h.session_id)).messages == expected_messages
    # Lease-expiry and settlement events may be appended, but original
    # application events must retain their exact identities and contents.
    final_events = {event.id: event for event in await h.store.list_events(h.session_id, limit=1000)}
    assert all(final_events[event.id] == event for event in events_before)

@pytest.mark.parametrize("changed", [None, "missing_flag", "unknown_flag", "bool_flag", "missing_material", "foreign_trace"])
def test_graph_verification_preparation_requires_stage19_and_exact_original_format(changed):
    from src.application.testing.verification_service import VerificationService
    from src.schemas.framework_approval import approval_value_hash
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from src.schemas.framework_verification_projection import VERIFICATION_PREPARATION_KEY
    from tests.test_runtime_binding_persistence import make_binding

    legacy = prepared_graph_input(make_binding("session-1", "turn-1"), "trace-1")
    raw = legacy.model_dump(mode="json")
    assert parse_graph_input_asset(raw).model_dump(mode="json") == raw
    assert legacy.required_message_stage_version == 12
    context = raw["runtime_preparation"]["initial_state"]["context_bundle"]
    context[VERIFICATION_PREPARATION_KEY] = VerificationService.prepare_projection(
        legacy.runtime_preparation.identity, trace_id="foreign" if changed == "foreign_trace" else "trace-1")
    raw["feature_flags"]["verification_projection_version"] = 1
    if changed == "missing_flag":
        raw["feature_flags"].pop("verification_projection_version")
    elif changed in {"unknown_flag", "bool_flag"}:
        raw["feature_flags"]["verification_projection_version"] = 2 if changed == "unknown_flag" else True
    elif changed == "missing_material":
        context.pop(VERIFICATION_PREPARATION_KEY)
    raw["asset_sha256"] = approval_value_hash({key: value for key, value in raw.items() if key != "asset_sha256"})
    if changed is None:
        assert parse_graph_input_asset(raw).required_message_stage_version == 19
    else:
        with pytest.raises(ValueError):
            parse_graph_input_asset(raw)

@pytest.mark.asyncio
@pytest.mark.parametrize("admission_window", ["normal", "delayed", "lost"])
async def test_claimed_framework_pause_resume_executes_from_frozen_graph_input(admission, monkeypatch, admission_window):
    import asyncio
    from contextlib import suppress

    from src.runtime.execution_context import current_framework_owner
    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
    from src.schemas.agent_task import AgentTaskCommandV2, FrameworkManualResumeTaskInput
    from src.schemas.framework_graph_input import FrameworkNativePause, FrameworkProjectionIdentity
    from src.schemas.session import ExecutionRequest, ResumeSessionRequest, SessionSnapshot, SessionStatus
    from tests.test_framework_message_stages import selected

    h = admission
    origin = await selected(h)
    stages = FrameworkMessageStages(h.tasks)
    session = await h.store.get_session(h.session_id)
    await stages.begin(origin.runtime_owner, message_source_manifest(
        session, h.binding, h.payload, modes=h.sessions._mode_registry.list(),
    ))
    execution = ExecutionRequest(
        turn_id=h.binding.turn_id, trace_id=origin.trace_id, session_id=h.session_id,
        user_message=h.payload.content, normalized_input=h.payload.content,
        mode_key="default", model_key="primary", runtime_binding=h.binding,
    )
    await stages.freeze_execution(origin.runtime_owner, execution)
    await stages.submit_runtime(origin.runtime_owner)

    snapshot_id = "claimed-resume-frozen-input-snapshot"
    snapshot_created_at = datetime.now(timezone.utc)
    identity = FrameworkProjectionIdentity(binding=h.binding, assistant_message_id="original-assistant",
        snapshot_id=snapshot_id, snapshot_version=1, snapshot_created_at=snapshot_created_at)
    original = prepared_graph_input(h.binding, origin.trace_id, identity=identity,
        feature_flags={"framework_pause_version": 1}, initial_state={
            "session_id": h.session_id, "turn_id": h.binding.turn_id, "trace_id": origin.trace_id,
            "selected_model_key": "primary", "user_message": h.payload.content,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json"), "framework_pause_version": 1},
            "event_log": [],
        })
    await stages.record_graph_input(origin.runtime_owner, original)
    pause = FrameworkNativePause(
        schema_version=1, protocol="enterprise_ai_qa_agent.framework_pause.v1",
        turn_id=h.binding.turn_id, boundary="after_model", reason="safe checkpoint",
        interrupt_id="claimed-resume-frozen-input-interrupt", checkpoint_id="claimed-resume-frozen-input-checkpoint",
        task_id="claimed-resume-frozen-input-native-task", task_name="framework_pause.after_model",
        task_path=["framework_pause.after_model"],
        resume_value={"type": "framework_pause_resume", "turn_id": h.binding.turn_id},
    )
    pending = {"turn_id": h.binding.turn_id,
        "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")},
        "native_pause": pause.model_dump(mode="json"), "resume_at": "native_checkpoint"}
    paused_state = {**original.runtime_preparation.initial_state, "pending_turn": pending,
        "model_response_summary": {"native_pause": pause.model_dump(mode="json")},
        "termination_reason": "paused", "control_state": "paused"}
    snapshot = SessionSnapshot(id=snapshot_id, session_id=h.session_id, version=1, stage="paused",
        created_at=snapshot_created_at, graph_state=paused_state)
    await h.store.save_snapshot(h.session_id, snapshot)
    await h.tasks.finish(origin, status="paused", result_status="paused")
    await h.store.update_status_and_mutate_metadata(h.session_id, status=SessionStatus.paused,
        allowed_current_statuses={SessionStatus.running}, mutate=lambda metadata, _status: metadata.update(pending_turn=pending))

    command = AgentTaskCommandV2(task_id="claimed-resume-frozen-input-task", operation="manual_resume",
        session_id=h.session_id, turn_id=h.binding.turn_id, request_id="claimed-resume-frozen-input-request",
        trace_id=origin.trace_id, runtime_binding=h.binding, parent_task_id=origin.id,
        reference_id=snapshot.id, project_id=origin.project_id)
    resumed = await h.tasks.submit_resume(command,
        ResumeSessionRequest(reason="continue from original pause", client_request_id=command.request_id),
        idempotency_key=command.request_id)
    claimed = await h.tasks.claim(resumed.id, worker_id="claimed-resume-frozen-input-worker", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="claimed-resume-frozen-input-resource", fencing_token=1)
    running = claimed
    assert running.runtime_owner is not None
    task_input = FrameworkManualResumeTaskInput.model_validate(running.input)
    observed = {}

    heartbeats = []
    renewals = []
    keep_alive = h.sessions._keep_turn_execution_alive
    begin = FrameworkMessageStages.begin_pause_resume
    renew = h.tasks.renew_framework_execution

    async def track_heartbeat(**kwargs):
        heartbeats.append(asyncio.current_task())
        return await keep_alive(**kwargs)

    async def track_renewal(task, lease_seconds):
        result = await renew(task, lease_seconds)
        renewals.append((task.id, result))
        return result

    async def admit(stages, owner, continuation):
        # §1358: the 2s lease elapsed before manual admission reached the
        # original stage fence. Delay outside the lock, keeping the real PG clock.
        if admission_window == "lost":
            assert await h.store.renew_turn_execution(h.session_id, running.lease_token, 0)
            await asyncio.wait_for(asyncio.Event().wait(), timeout=5)
        if admission_window == "delayed":
            await asyncio.sleep(2.1)
            assert renewals and renewals[0] == (running.id, True)
        return await begin(stages, owner, continuation)

    if admission_window != "normal":
        assert await renew(running, 2)
        monkeypatch.setattr(h.sessions, "_turn_execution_lease_seconds", 2)
        monkeypatch.setattr(h.sessions, "_turn_execution_heartbeat_seconds", .1)
    monkeypatch.setattr(h.sessions, "_keep_turn_execution_alive", track_heartbeat)
    monkeypatch.setattr(h.tasks, "renew_framework_execution", track_renewal)
    monkeypatch.setattr(FrameworkMessageStages, "begin_pause_resume", admit)

    class RuntimeBoundaryReached(Exception):
        pass

    async def resume_turn(session_arg, snapshot_arg, **kwargs):
        assert len(heartbeats) == 1 and not heartbeats[0].done()
        if admission_window != "normal":
            assert renewals and all(item == (running.id, True) for item in renewals)
        observed["owner"] = current_framework_owner()
        observed["session_id"] = session_arg.id
        observed["snapshot_id"] = snapshot_arg.id
        observed["graph_input"] = kwargs.get("framework_graph_input")
        observed["projection_identity"] = kwargs.get("projection_identity")
        observed["has_result_callback"] = callable(kwargs.get("on_runtime_result"))
        observed["has_preparation_callback"] = callable(kwargs.get("on_graph_input"))
        raise RuntimeBoundaryReached

    monkeypatch.setattr(h.sessions._runtime_service, "resume_turn", resume_turn)
    ownership_monitor = asyncio.create_task(asyncio.Event().wait())
    try:
        if admission_window == "lost":
            from src.runtime.store import ContinuationLeaseLostError

            before = stages.get(origin.id, h.session_id, include_continuations=True)
            with pytest.raises(ContinuationLeaseLostError, match="heartbeat cannot confirm ownership"):
                await h.sessions.execute_claimed_resume(running, ownership_monitor=ownership_monitor)
            assert renewals[-1] == (running.id, False)
            assert len(heartbeats) == 1 and heartbeats[0].done()
            assert not observed
            assert stages.get(origin.id, h.session_id, include_continuations=True) == before
            return
        with pytest.raises(RuntimeBoundaryReached):
            await h.sessions.execute_claimed_resume(running, ownership_monitor=ownership_monitor)
    finally:
        ownership_monitor.cancel()
        with suppress(asyncio.CancelledError):
            await ownership_monitor

    assert len(heartbeats) == 1 and heartbeats[0].done()
    assert observed == {
        "owner": running.runtime_owner,
        "session_id": h.session_id,
        "snapshot_id": snapshot.id,
        "graph_input": original,
        "projection_identity": task_input.continuation.projection_identity,
        "has_result_callback": True,
        "has_preparation_callback": True,
    }
    saved = stages.get(origin.id, h.session_id, include_continuations=True)
    assert saved.pause_resumes[-1].task_id == running.id
    assert saved.pause_resumes[-1].intent == task_input.continuation


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before_model", "after_model"])
async def test_persisted_child_pause_resumes_in_a_fresh_worker_process(admission, tmp_path, boundary):
    import asyncio
    import json
    import multiprocessing
    from uuid import uuid4

    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter
    from src.application.runtime.runtime_service import RuntimeService
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.registry.tools import ToolRegistry
    from src.runtime.control import RuntimeControlRegistry
    from src.runtime.framework_message_stages import FrameworkMessageStages
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.schemas.agent_task import AgentTaskCommandV2
    from src.schemas.framework_graph_input import FrameworkNativePause
    from src.schemas.session import ResumeSessionRequest, SessionStatus
    from tests.framework_worker_diagnostics import native_pause_resume_worker_process
    from tests.test_deep_agent_runtime_adapter import subagent_audit_fixture, _ModelRuntimeStub
    from tests.test_framework_message_stages import run

    h = admission
    h.settings.deep_agents.checkpoint_schema = f"native_child_{uuid4().hex}"
    h.settings.deep_agents.pause_requests_enabled = True
    h.payload = h.payload.model_copy(update={"model_key": "primary", "context": {"project_root": str(tmp_path)}})
    provider = DeepAgentCheckpointProvider(h.settings)
    queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
        group="cross-process-native-resume", client=h.redis)
    process = None
    stages = FrameworkMessageStages(h.tasks)
    origin = await selected(h)
    reason = "hold child " + boundary

    async def on_model(number):
        if number == 2 and boundary == "after_model":
            assert await h.tasks.pause(h.session_id, reason=reason)

    async def probe():
        if boundary == "before_model" and any(event.type == "graph.subagent_started"
                for event in await h.store.list_events(h.session_id)):
            assert await h.tasks.pause(h.session_id, reason=reason)
        return await h.tasks.pause_request(origin.id)

    try:
        fake, _, calls = subagent_audit_fixture(tmp_path, None, before_model=on_model)
        adapter = DeepAgentRuntimeAdapter(model_resolver=fake._model_resolver, checkpointer_factory=provider.open)
        runtime = RuntimeService(graph=None, model_runtime_service=_ModelRuntimeStub(), tool_runtime_service=object(),
            tool_registry=ToolRegistry(), runtime_control=RuntimeControlRegistry(),
            deep_agent_bound_runtime_adapter=adapter, deep_agent_enabled=True, deep_agent_pause_requests_enabled=True,
            deep_agent_read_only_filesystem_enabled=True, deep_agent_cognitive_subagents_enabled=True,
            deep_agent_subagent_pause_enabled=True,
            framework_capabilities=FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
        h.sessions._runtime_service = runtime
        runtime.register_pause_probe(h.session_id, probe)
        try:
            await run(h, origin)
        finally:
            runtime.unregister_pause_probe(h.session_id, probe)
        snapshot = await h.store.get_latest_snapshot(h.session_id)
        assert snapshot.stage == "paused"
        pause = FrameworkNativePause.model_validate(snapshot.graph_state["pending_turn"]["native_pause"])
        assert pause.schema_version == 3 and pause.boundary == boundary and pause.reason == reason
        assert len(calls) == (1 if boundary == "before_model" else 2)
        assert await h.tasks.pause_request(origin.id) == (True, reason)
        from src.schemas.framework_graph_input import parse_graph_input_asset

        admitted = stages.get(origin.id, h.session_id)
        assert admitted.schema_version == 65
        assert parse_graph_input_asset(admitted.source_manifest["graph_input_asset"]).required_message_stage_version == 61
        assert admitted.source_manifest["submission_source"]["before_sha256"] == admitted.source_manifest["runtime_source_sha256"]
        await h.tasks.finish(origin, status="paused", result_status="paused")
        await provider.close()
        await queue.connect()
        assert await h.outbox.relay_once(queue, limit=1) == 1
        delivery, = await queue.consume(consumer="child-original", count=1, block_ms=1)
        assert delivery.payload["task_id"] == origin.id
        assert await queue.ack(delivery.message_id) == 1
        command = AgentTaskCommandV2(task_id="child-resume", operation="manual_resume", session_id=h.session_id,
            turn_id=h.binding.turn_id, request_id="child-resume-request", trace_id=origin.trace_id,
            runtime_binding=h.binding, parent_task_id=origin.id, reference_id=snapshot.id, project_id=origin.project_id)
        resumed = await h.tasks.submit_resume(command,
            ResumeSessionRequest(reason="continue child", client_request_id=command.request_id),
            idempotency_key=command.request_id)
        assert await h.outbox.relay_once(queue) == 1
        result_key = f"{h.prefix}:native-resume-worker-result"
        process = multiprocessing.get_context("spawn").Process(target=native_pause_resume_worker_process,
            args=(h.settings, h.prefix, h.binding, result_key))
        process.start()
        await asyncio.to_thread(process.join, 60)
        observed = await h.redis.get(result_key)
        assert process.exitcode == 0, observed
        assert json.loads(observed)["processed"] == 1
        saved = await h.tasks.get(resumed.id)
        assert (saved.status, saved.result_status) == ("completed", "completed"), saved.error_code
        assert saved.worker_id == "cross-process-native-resume"
        assert int(await h.redis.get(f"{h.prefix}:native-resume-child-model-calls")) + len(calls) == 3
        assert await h.redis.get(f"{h.prefix}:native-resume-child-finalizer-calls") == "1"
        assert not await queue.pending()
        assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
        session = await h.store.get_session(h.session_id)
        assert session.status == SessionStatus.completed
        assert session.messages[-1].content == "cross-process resume model call"
        saved_stage = stages.get(origin.id, h.session_id, include_continuations=True)
        assert saved_stage.phase == "projected" and saved_stage.pause_resumes[0].intent.native_pause == pause
        assert saved_stage.pause_resumes[0].owner_epoch > origin.runtime_owner.owner_epoch
        events = [event.payload["subagent_event"] for event in await h.store.list_events(h.session_id)
            if event.type.startswith("graph.subagent_")]
        assert [event["type"] for event in events] == ["started", "paused", "started", "completed"]
        assert {event["checkpoint_namespace"] for event in events} == {pause.subagent.checkpoint_namespace}
    finally:
        if process is not None:
            if process.is_alive():
                process.terminate()
                await asyncio.to_thread(process.join, 10)
            process.close()
        await queue.close()
        await provider.close()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {h.settings.deep_agents.checkpoint_schema} CASCADE")


@pytest.mark.asyncio
async def test_official_deepagents_native_pause_resumes_after_manual_resume_owner_replacement(admission):
    """A persisted native pause is resumed by the replacement task owner."""
    from dataclasses import replace
    from uuid import uuid4

    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage
    from pydantic import PrivateAttr

    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter, DeepAgentRuntimeRequest
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.execution_context import framework_owner_scope
    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
    from src.schemas.agent_task import AgentTaskCommandV2, FrameworkManualResumeTaskInput
    from src.schemas.framework_graph_input import FrameworkNativePause, FrameworkProjectionIdentity
    from src.schemas.session import ExecutionRequest, ResumeSessionRequest, SessionSnapshot, SessionStatus

    h = admission
    h.settings.deep_agents.checkpoint_schema = f"native_resume_{uuid4().hex}"
    provider = DeepAgentCheckpointProvider(h.settings)
    stages = FrameworkMessageStages(h.tasks)
    origin = await selected(h)
    session = await h.store.get_session(h.session_id)
    try:
        await stages.begin(origin.runtime_owner, message_source_manifest(
            session, h.binding, h.payload, modes=h.sessions._mode_registry.list(),
        ))
        execution = ExecutionRequest(
            turn_id=h.binding.turn_id, trace_id=origin.trace_id, session_id=h.session_id,
            user_message=h.payload.content, normalized_input=h.payload.content,
            mode_key="default", model_key="primary", runtime_binding=h.binding,
        )
        await stages.freeze_execution(origin.runtime_owner, execution)
        await stages.submit_runtime(origin.runtime_owner)

        snapshot_created_at = datetime.now(timezone.utc)
        identity = FrameworkProjectionIdentity(
            binding=h.binding, assistant_message_id="native-resume-assistant",
            snapshot_id="native-resume-pause-snapshot", snapshot_version=1,
            snapshot_created_at=snapshot_created_at,
        )
        original = prepared_graph_input(
            h.binding, origin.trace_id, identity=identity,
            feature_flags={"framework_pause_version": 1},
            initial_state={
                "session_id": h.session_id, "turn_id": h.binding.turn_id,
                "trace_id": origin.trace_id, "selected_model_key": "primary",
                "user_message": h.payload.content,
                "context_bundle": {
                    "runtime_binding": h.binding.model_dump(mode="json"),
                    "framework_pause_version": 1,
                },
                "event_log": [],
            },
        )
        await stages.record_graph_input(origin.runtime_owner, original)

        class Model(FakeMessagesListChatModel):
            _calls: int = PrivateAttr(default=0)

            def bind_tools(self, tools, **kwargs):
                return self

            async def ainvoke(self, *args, **kwargs):
                self._calls += 1
                return await super().ainvoke(*args, **kwargs)

            @property
            def calls(self):
                return self._calls

        model = Model(responses=[AIMessage(content="resumed from the native checkpoint")])

        async def resolve(_key):
            return model

        adapter = DeepAgentRuntimeAdapter(model_resolver=resolve, checkpointer_factory=provider.open)
        request = DeepAgentRuntimeRequest(
            session_id=h.session_id, turn_id=h.binding.turn_id, trace_id=origin.trace_id,
            model_key="primary", system_prompt="Resume the paused turn.",
            messages=[{"role": "user", "content": h.payload.content}],
            checkpoint_namespace=h.binding.checkpoint_namespace,
            pause_probe=lambda: _pause_once(),
        )

        pause_requested = True

        async def _pause_once():
            nonlocal pause_requested
            requested = pause_requested
            pause_requested = False
            return requested, "safe checkpoint before owner replacement"

        with framework_owner_scope(origin.runtime_owner):
            paused_result = await adapter.execute(request)
        pause = FrameworkNativePause.model_validate(paused_result.metadata["native_pause"])
        pending = {
            "turn_id": h.binding.turn_id,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")},
            "native_pause": pause.model_dump(mode="json"),
            "resume_at": "native_checkpoint",
        }
        paused_state = {
            **original.runtime_preparation.initial_state,
            "pending_turn": pending,
            "model_response_summary": {"native_pause": pause.model_dump(mode="json")},
            "termination_reason": "paused", "control_state": "paused",
        }
        await h.store.save_snapshot(h.session_id, SessionSnapshot(
            id=identity.snapshot_id, session_id=h.session_id, version=identity.snapshot_version,
            stage="paused", created_at=snapshot_created_at, graph_state=paused_state,
        ))
        await h.tasks.finish(origin, status="paused", result_status="paused")
        await h.store.update_status_and_mutate_metadata(
            h.session_id, status=SessionStatus.paused,
            allowed_current_statuses={SessionStatus.running},
            mutate=lambda metadata, _status: metadata.update(pending_turn=pending),
        )

        command = AgentTaskCommandV2(
            task_id="native-resume-owner-replacement-task", operation="manual_resume",
            session_id=h.session_id, turn_id=h.binding.turn_id,
            request_id="native-resume-owner-replacement-request", trace_id=origin.trace_id,
            runtime_binding=h.binding, parent_task_id=origin.id,
            reference_id=identity.snapshot_id, project_id=origin.project_id,
        )
        resumed = await h.tasks.submit_resume(
            command,
            ResumeSessionRequest(reason="continue from native checkpoint", client_request_id=command.request_id),
            idempotency_key=command.request_id,
        )
        replacement = await h.tasks.claim(
            resumed.id, worker_id="native-resume-replacement-worker", expected_binding=h.binding,
        )
        await h.tasks.begin(replacement, resource_id="native-resume-replacement-resource", fencing_token=1)
        task_input = FrameworkManualResumeTaskInput.model_validate(replacement.input)
        await stages.begin_pause_resume(replacement.runtime_owner, task_input.continuation)

        with framework_owner_scope(replacement.runtime_owner):
            continued = await adapter.execute(replace(
                request, resume={pause.interrupt_id: pause.resume_value},
            ))

        assert continued.output_text == "resumed from the native checkpoint"
        assert continued.interrupts == [] and continued.metadata.get("native_pause") is None
        assert model.calls == 1
        assert replacement.runtime_owner.owner_epoch > origin.runtime_owner.owner_epoch
        async with provider.open() as reader:
            assert await reader.aget_tuple({"configurable": {
                "thread_id": h.binding.thread_id, "checkpoint_ns": h.binding.checkpoint_namespace,
            }}) is not None
    finally:
        await provider.close()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {h.settings.deep_agents.checkpoint_schema} CASCADE")


@pytest.mark.asyncio
@pytest.mark.parametrize("kill_before_ack", [False, True, "asset_before_commit", "before_asset", "second_before_asset", "natural_before_asset"])
async def test_official_deepagents_native_pause_resumes_in_a_fresh_worker_process(admission, kill_before_ack):
    """A fresh v2 Worker must reacquire the persisted pause owner and checkpoint."""
    import asyncio
    import json
    import multiprocessing
    from contextlib import AsyncExitStack
    from uuid import uuid4

    from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
    from langchain_core.messages import AIMessage
    from pydantic import PrivateAttr
    from redis.asyncio import Redis

    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter, DeepAgentRuntimeRequest
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.execution_context import framework_owner_scope
    from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
    from src.schemas.agent_task import AgentTaskCommandV2
    from src.schemas.framework_graph_input import FrameworkNativePause, FrameworkProjectionIdentity
    from src.schemas.framework_harness_settings import FrameworkHarnessSettings, HARNESS_SETTINGS_KEY
    from src.schemas.session import ExecutionRequest, ResumeSessionRequest, SessionSnapshot, SessionStatus
    from tests.framework_worker_diagnostics import native_pause_resume_worker_process

    h = admission
    natural_expiry = kill_before_ack == "natural_before_asset"
    repeat_pause = kill_before_ack in {"second_before_asset", "natural_before_asset"}
    kill_before_asset = kill_before_ack in {"before_asset", "second_before_asset", "natural_before_asset"}
    kill_before_commit = kill_before_ack in {"asset_before_commit", "before_asset", "second_before_asset", "natural_before_asset"}
    h.settings.deep_agents.checkpoint_schema = f"native_resume_worker_{uuid4().hex}"
    provider = DeepAgentCheckpointProvider(h.settings)
    stages = FrameworkMessageStages(h.tasks)
    origin = await selected(h)
    session = await h.store.get_session(h.session_id)
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream,
        group="cross-process-native-resume", client=h.redis)
    waiting = Redis.from_url(h.settings.database.redis_url, decode_responses=True, socket_timeout=60)
    process = None
    control_stack = AsyncExitStack()
    try:
        await stages.begin(origin.runtime_owner, message_source_manifest(
            session, h.binding, h.payload, modes=h.sessions._mode_registry.list(),
        ))
        execution = ExecutionRequest(
            turn_id=h.binding.turn_id, trace_id=origin.trace_id, session_id=h.session_id,
            user_message=h.payload.content, normalized_input=h.payload.content,
            mode_key="default", model_key="primary", runtime_binding=h.binding,
        )
        await stages.freeze_execution(origin.runtime_owner, execution)
        await stages.submit_runtime(origin.runtime_owner)

        snapshot_created_at = datetime.now(timezone.utc)
        identity = FrameworkProjectionIdentity(
            binding=h.binding, assistant_message_id="native-worker-assistant",
            snapshot_id="native-worker-pause-snapshot", snapshot_version=1,
            snapshot_created_at=snapshot_created_at,
        )
        harness_settings = FrameworkHarnessSettings(
            pilot_stage="DA-E1", read_only_filesystem_enabled=False,
            read_only_max_file_size_mb=10, read_only_max_output_chars=120000,
            cognitive_planning_enabled=False, cognitive_subagents_enabled=False,
            max_subagent_calls_per_turn=1, subagent_model_call_limit=6,
            subagent_tool_call_limit=12,
        )
        harness_wire = harness_settings.model_dump()
        from src.application.testing.verification_service import VerificationService
        from src.schemas.framework_graph_input import (
            FrameworkTerminalEventPreparation, RESULT_PROJECTION_VERSION_KEY, TERMINAL_EVENT_PREPARATION_KEY,
        )
        from src.schemas.framework_verification_projection import VERIFICATION_PREPARATION_KEY
        from src.runtime.execution_logging import GRAPH_EVENT_LOG_VERSION_KEY

        terminal_rules = FrameworkTerminalEventPreparation(schema_version=1, timestamp_source="native_checkpoint.ts",
            pilot_stage="DA-E1", adapter_stage="DA-E1").model_dump(mode="json")
        verification = VerificationService.prepare_projection(identity, trace_id=origin.trace_id, mode_key="default")
        original = prepared_graph_input(
            h.binding, origin.trace_id, identity=identity,
            context={HARNESS_SETTINGS_KEY: harness_wire},
            feature_flags={"framework_pause_version": 1, "harness_settings_version": 1,
                "result_projection_version": 1, "terminal_event_projection_version": 1,
                "verification_projection_version": verification["schema_version"],
                "governed_tools": False,
                "read_only_filesystem": False, "cognitive_planning": False,
                "cognitive_subagents": False},
            initial_state={
                "session_id": h.session_id, "turn_id": h.binding.turn_id,
                "trace_id": origin.trace_id, "selected_model_key": "primary",
                "user_message": h.payload.content,
                "context_bundle": {
                    "runtime_binding": h.binding.model_dump(mode="json"),
                    "framework_pause_version": 1,
                    HARNESS_SETTINGS_KEY: harness_wire,
                    RESULT_PROJECTION_VERSION_KEY: 1,
                    TERMINAL_EVENT_PREPARATION_KEY: terminal_rules,
                    VERIFICATION_PREPARATION_KEY: verification,
                    GRAPH_EVENT_LOG_VERSION_KEY: 1,
                },
                "event_log": [],
            },
        )
        await stages.record_graph_input(origin.runtime_owner, original)

        class Model(FakeMessagesListChatModel):
            _calls: int = PrivateAttr(default=0)

            def bind_tools(self, tools, **kwargs):
                return self

            async def ainvoke(self, *args, **kwargs):
                self._calls += 1
                return await super().ainvoke(*args, **kwargs)

            @property
            def calls(self):
                return self._calls

        model = Model(responses=[AIMessage(content="cross-process native result")])

        async def resolve(_key):
            return model

        pause_requested = True

        async def _pause_once():
            nonlocal pause_requested
            requested = pause_requested
            pause_requested = False
            return requested, "safe checkpoint before process replacement"

        adapter = DeepAgentRuntimeAdapter(model_resolver=resolve, checkpointer_factory=provider.open)
        request = DeepAgentRuntimeRequest(
            session_id=h.session_id, turn_id=h.binding.turn_id, trace_id=origin.trace_id,
            model_key="primary", system_prompt="Resume the paused turn.",
            messages=[{"role": "user", "content": h.payload.content}],
            checkpoint_namespace=h.binding.checkpoint_namespace,
            pause_probe=lambda: _pause_once(),
        )
        with framework_owner_scope(origin.runtime_owner):
            paused_result = await adapter.execute(request)
        pause = FrameworkNativePause.model_validate(paused_result.metadata["native_pause"])
        pending = {
            "turn_id": h.binding.turn_id,
            "context_bundle": {"runtime_binding": h.binding.model_dump(mode="json")},
            "native_pause": pause.model_dump(mode="json"),
            "resume_at": "native_checkpoint",
        }
        paused_state = {
            **original.runtime_preparation.initial_state,
            "pending_turn": pending,
            "model_response_summary": {"native_pause": pause.model_dump(mode="json")},
            "termination_reason": "paused", "control_state": "paused",
        }
        await h.store.save_snapshot(h.session_id, SessionSnapshot(
            id=identity.snapshot_id, session_id=h.session_id, version=identity.snapshot_version,
            stage="paused", created_at=snapshot_created_at, graph_state=paused_state,
        ))
        await h.tasks.finish(origin, status="paused", result_status="paused")
        await h.store.update_status_and_mutate_metadata(
            h.session_id, status=SessionStatus.paused,
            allowed_current_statuses={SessionStatus.running},
            mutate=lambda metadata, _status: metadata.update(pending_turn=pending),
        )

        command = AgentTaskCommandV2(
            task_id="native-worker-resume-task", operation="manual_resume",
            session_id=h.session_id, turn_id=h.binding.turn_id,
            request_id="native-worker-resume-request", trace_id=origin.trace_id,
            runtime_binding=h.binding, parent_task_id=origin.id,
            reference_id=identity.snapshot_id, project_id=origin.project_id,
        )
        await queue.connect()
        assert await h.outbox.relay_once(queue, limit=1) == 1
        original_delivery = await queue.consume(
            consumer="cross-process-native-resume-prelude", count=1, block_ms=1,
        )
        assert len(original_delivery) == 1
        assert original_delivery[0].payload["task_id"] == origin.id
        assert await queue.ack(original_delivery[0].message_id) == 1
        if natural_expiry:
            h.settings.orchestration = h.settings.orchestration.model_copy(update={
                "turn_execution_lease_seconds": 2, "turn_execution_heartbeat_seconds": .1,
                "resource_default_lease_seconds": 2,
            })
        resumed = await h.tasks.submit_resume(
            command,
            ResumeSessionRequest(reason="continue from native checkpoint", client_request_id=command.request_id),
            idempotency_key=command.request_id,
        )
        assert await h.outbox.relay_once(queue) == 1
        result_key = f"{h.prefix}:native-resume-worker-result"
        if repeat_pause:
            import httpx
            from tests.test_framework_pause_requests import native_pause_control_api

            h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": True})
            api_origin = await control_stack.enter_async_context(native_pause_control_api(h))
            # The first continuation executes one model call, then persists a
            # second real native pause at after_model in a separate Worker.
            process = multiprocessing.get_context("spawn").Process(
                target=native_pause_resume_worker_process,
                args=(h.settings, h.prefix, h.binding, result_key, None, False, None, False, None, True),
            )
            process.start()
            reached = await waiting.blpop(f"{h.prefix}:native-pause-inflight", timeout=50)
            assert reached is not None and reached[1] == "model-returned"
            async with httpx.AsyncClient(base_url=api_origin, timeout=20) as client:
                response = await client.post(f"/sessions/{h.session_id}/pause", json={
                    "reason": "second safe checkpoint after model", "source": "separate-api"})
            assert response.status_code == 200, response.text
            assert response.json()["control_state"] == "pause_requested"
            assert (await h.tasks.get(resumed.id)).status == "running"
            assert await h.tasks.pause_request(resumed.id) == (True, "second safe checkpoint after model")
            await h.redis.rpush(f"{h.prefix}:native-pause-release", "return-inflight-model")
            await asyncio.to_thread(process.join, 60)
            observed = await h.redis.get(result_key)
            assert process.exitcode == 0, observed
            assert json.loads(observed or "{}") == {"processed": 1, "model_calls": 1}
            process.close()
            process = None
            first_resume = await h.tasks.get(resumed.id)
            assert first_resume.status == "paused" and first_resume.result_status == "paused"
            assert first_resume.pause_requested is True
            assert not [lease for lease in await h.resources.list_active() if lease["session_id"] == h.session_id]
            second_snapshot = await h.store.get_latest_snapshot(h.session_id)
            assert second_snapshot.stage == "paused"
            pending = second_snapshot.graph_state["pending_turn"]
            next_pause = FrameworkNativePause.model_validate(pending["native_pause"])
            assert next_pause.boundary == "after_model"
            assert next_pause.checkpoint_id != pause.checkpoint_id
            assert next_pause.interrupt_id != pause.interrupt_id
            second_command = command.model_copy(update={
                "task_id": "native-worker-second-resume-task", "request_id": "native-worker-second-resume-request",
                "parent_task_id": first_resume.id, "reference_id": second_snapshot.id,
            })
            # Closing new pause admission must not strand this already
            # checkpointed continuation. Resume routing uses server originals.
            await control_stack.aclose()
            h.settings.deep_agents = h.settings.deep_agents.model_copy(update={"pause_requests_enabled": False})
            api_origin = await control_stack.enter_async_context(native_pause_control_api(h))
            resume_payload = ResumeSessionRequest(reason="continue second native pause",
                client_request_id=second_command.request_id).model_dump(mode="json")
            async with httpx.AsyncClient(base_url=api_origin, timeout=20) as client:
                response = await client.post(f"/sessions/{h.session_id}/resume", json=resume_payload)
                assert response.status_code == 202, response.text
                repeated = await client.post(f"/sessions/{h.session_id}/resume", json=resume_payload)
            assert repeated.status_code == 202 and repeated.json()["task"]["id"] == response.json()["task"]["id"]
            resumed = await h.tasks.get(response.json()["task"]["id"])
            assert resumed.parent_task_id == first_resume.id and resumed.runtime_binding == h.binding
            assert await h.outbox.relay_once(queue) == 1
            await h.redis.delete(result_key)
        ack_gate = f"{h.prefix}:native-resume-ack-gate" if kill_before_ack and not kill_before_commit else None
        finalization_gate = f"{h.prefix}:native-resume-finalization-gate" if kill_before_commit and not kill_before_asset else None
        freeze_gate = f"{h.prefix}:native-resume-freeze-gate" if kill_before_asset else None
        process = multiprocessing.get_context("spawn").Process(
            target=native_pause_resume_worker_process,
            args=(h.settings, h.prefix, h.binding, result_key, ack_gate, False, finalization_gate, False, freeze_gate),
        )
        process.start()
        terminal = None
        commit_before = None
        native_before = None
        asset_before = None
        source_before = None
        if kill_before_ack:
            from tests.test_framework_partial_projection_recovery import expire, reap_dead_worker_resources

            reached = await waiting.blpop(freeze_gate or finalization_gate or ack_gate, timeout=50)
            gate_task = await h.tasks.get(resumed.id)
            assert reached is not None and reached[1] == (
                "native-result-before-asset" if kill_before_asset else
                "result-frozen" if kill_before_commit else "application-committed"), {
                    "exitcode": process.exitcode, "worker": await h.redis.get(result_key),
                    "status": gate_task.status, "error_code": gate_task.error_code,
                }
            if repeat_pause:
                async with httpx.AsyncClient(base_url=api_origin, timeout=20) as client:
                    running_retry = await client.post(f"/sessions/{h.session_id}/resume", json=resume_payload)
                assert running_retry.status_code == 202, running_retry.text
                assert running_retry.json()["task"]["id"] == resumed.id
                assert running_retry.json()["task"]["status"] == "running"
                assert await h.outbox.relay_once(queue) == 0
            before_ack = stages.get(origin.id, h.session_id, include_continuations=True)
            assert before_ack.phase == "runtime_submitted" and before_ack.result_reference is None
            if kill_before_asset:
                assert "runtime_result_asset" not in before_ack.source_manifest
                assert resumed.id in before_ack.source_manifest["pause_resume_graph_inputs"]
                if repeat_pause:
                    from src.runtime.framework_message_stages import (
                        FrameworkMessageStageRecoveryRequired, require_pause_resume_recovery_position,
                    )

                    for producer, message_predecessor in ((first_resume, origin.id), (gate_task, "foreign-message")):
                        record = producer.model_dump(mode="json")
                        record["input_payload"] = record.pop("input")
                        with pytest.raises(FrameworkMessageStageRecoveryRequired, match="message and pause lineage"):
                            require_pause_resume_recovery_position(before_ack, record,
                                message_predecessor_id=message_predecessor)
            else:
                asset_before = before_ack.source_manifest["runtime_result_asset"]
            if kill_before_commit:
                assert "application_projection_commit" not in before_ack.source_manifest
                assert await h.redis.get(f"{h.prefix}:native-resume-child-finalizer-calls") == ("1" if repeat_pause else None)
                still_paused = await h.store.get_session(h.session_id)
                assert still_paused.metadata["pending_turn"] == pending
            else:
                commit_before = before_ack.source_manifest["application_projection_commit"]
            assert int(await h.redis.get(f"{h.prefix}:native-resume-child-model-calls")) == 1
            assert len(await queue.pending()) == 1
            async with provider.open() as reader:
                native_before = await reader.aget_tuple({"configurable": {
                    "thread_id": h.binding.thread_id, "checkpoint_ns": h.binding.checkpoint_namespace}})
            assert native_before is not None
            process.kill()
            await asyncio.to_thread(process.join, 10)
            assert not process.is_alive() and process.exitcode != 0
            process.close()
            process = None
            active = await h.tasks.get(resumed.id)
            if natural_expiry:
                from langgraph.checkpoint.base import empty_checkpoint
                from src.runtime.store import ContinuationLeaseLostError

                expired_identities = [await observe_natural_native_owner_expiry(h, active)]

                async def reject_expired_native_writes(identity):
                    async with provider.open(owner=identity) as writer:
                        with pytest.raises(ContinuationLeaseLostError):
                            await writer.aput(native_before.config, empty_checkpoint(), {}, {})
                        with pytest.raises(ContinuationLeaseLostError):
                            await writer.aput_writes(native_before.config, [("messages", "stale write")], "stale-task")

                await reject_expired_native_writes(expired_identities[0])
                terminal = await h.tasks.claim(active.id, worker_id="natural-expiry-observer", expected_binding=h.binding)
            else:
                terminal = await expire(h, active)
            assert terminal.status == "recovery_required" and terminal.error_code == "execution_owner_expired"
            if kill_before_asset:
                from src.runtime.framework_runtime_results import FrameworkRuntimeResults

                if repeat_pause:
                    from src.runtime.framework_message_result_reader import read_message_originals

                    # A valid earlier pause is not this invocation's direct
                    # parent, and a foreign project cannot replace its root.
                    for target, changes in (
                        (resumed.id, {"parent_task_id": origin.id}),
                        (origin.id, {"project_id": str(uuid4())}),
                    ):
                        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                            try:
                                field, value = next(iter(changes.items()))
                                cur.execute(f"UPDATE {h.tasks._tasks} SET {field}=%s WHERE id=%s", (value, target))
                                with pytest.raises(FrameworkMessageStageRecoveryRequired):
                                    read_message_originals(cur, h.tasks, h.binding, resumed.id, allow_unsealed=True)
                            finally:
                                conn.rollback()
                source_before = await FrameworkRuntimeResults(h.tasks).read_completed_message(
                    h.binding, resumed.id, native_reader=adapter.open_native_reader)
                assert source_before.runtime_result.state["user_message"] == h.payload.content
                if repeat_pause:
                    event_log = source_before.graph_input_asset.runtime_preparation.initial_state["event_log"]
                    assert source_before.completion.returned_event_offset == len(event_log) - 1 > 0
                    assert source_before.runtime_result.events[0].id == event_log[-1]["id"]
                assert "runtime_result_asset" not in stages.get(
                    origin.id, h.session_id, include_continuations=True).source_manifest
            if natural_expiry:
                # Both short leases were configured before claim. Never renew
                # either lease to zero/one or rewrite an expiration after kill.
                await reap_naturally_expired_native_resources(h)
            else:
                await reap_dead_worker_resources(h)
            # Reclaim the original delivery, then consume the proven result-only
            # successor in another cold process. Neither may reenter Runtime.
            for index in range(4 if natural_expiry else 2):
                second_loss_gate = f"{h.prefix}:native-finalizer-second-loss" if natural_expiry and index == 1 else None
                await h.redis.delete(result_key)
                process = multiprocessing.get_context("spawn").Process(
                    target=native_pause_resume_worker_process,
                    args=(h.settings, h.prefix, h.binding, result_key, None,
                        not kill_before_commit, second_loss_gate, kill_before_commit),
                )
                process.start()
                if second_loss_gate is not None:
                    reached = await waiting.blpop(second_loss_gate, timeout=50)
                    assert reached is not None and reached[1] == "result-frozen"
                    second_loss_stage = stages.get(origin.id, h.session_id, include_continuations=True)
                    second_loss_task = await h.tasks.get(second_loss_stage.current_task_id)
                    assert second_loss_task.operation == "message_recover" and second_loss_task.status == "running"
                    assert second_loss_task.parent_task_id == resumed.id
                    assert second_loss_stage.recoveries[-1].resume_phase == "pause_finalizing"
                    assert "application_projection_commit" not in second_loss_stage.source_manifest
                    original_asset = second_loss_stage.source_manifest["runtime_result_asset"]
                    assert original_asset["task_id"] == resumed.id
                    # A real public input arrives while this finalizer is
                    # still in flight. The API's unchanged legacy route is
                    # intentional: mixed queues must not bypass the old Turn.
                    from src.runtime.task_deferred import TaskDeferred

                    later_payload = {"content": "keep this queued input after both owner losses", "submit_mode": "queued",
                        "source": "separate-api", "metadata": {"client_message_id": "later-native-recovery-input"}}
                    async with httpx.AsyncClient(base_url=api_origin, timeout=20) as client:
                        later_responses = await asyncio.gather(*(client.post(
                            f"/sessions/{h.session_id}/messages", json=later_payload) for _ in range(2)))
                    assert {response.status_code for response in later_responses} == {202}, [response.text for response in later_responses]
                    assert len({response.json()["task"]["id"] for response in later_responses}) == 1
                    later_task = await h.tasks.get(later_responses[0].json()["task"]["id"])
                    assert later_task.status == "queued" and later_task.attempt_no == 0 and later_task.runtime_binding is None
                    assert later_task.turn_id != h.binding.turn_id
                    queued_session = await h.store.get_session(h.session_id)
                    later_message, = [message for message in queued_session.messages if message.id == later_task.user_message_id]
                    assert later_message.content == later_payload["content"]
                    assert later_message.metadata["delivery_status"] == "queued"
                    assert later_message.metadata["context_eligible"] is False
                    await h.store.update_status_and_mutate_metadata(h.session_id, status=None,
                        mutate=lambda metadata, _status: metadata.update(unrelated_preference="retain during recovery"))
                    with pytest.raises(TaskDeferred, match="Pending framework Turn must settle"):
                        await h.tasks.claim(later_task.id, worker_id="must-wait-before-second-loss")
                    assert await h.tasks.get(later_task.id) == later_task
                    process.kill()
                    await asyncio.to_thread(process.join, 10)
                    assert not process.is_alive() and process.exitcode != 0
                    process.close()
                    process = None
                    expired_identities.append(await observe_natural_native_owner_expiry(h, second_loss_task))
                    assert expired_identities[1].owner_epoch > expired_identities[0].owner_epoch
                    await reject_expired_native_writes(expired_identities[1])
                    second_terminal = await h.tasks.claim(second_loss_task.id,
                        worker_id="second-natural-expiry-observer", expected_binding=h.binding)
                    assert second_terminal.status == "recovery_required"
                    assert second_terminal.error_code == "execution_owner_expired"
                    with pytest.raises(TaskDeferred, match="Pending framework Turn must settle"):
                        await h.tasks.claim(later_task.id, worker_id="must-wait-after-second-loss")
                    assert await h.tasks.get(later_task.id) == later_task
                    await reap_naturally_expired_native_resources(h)
                    continue
                await asyncio.to_thread(process.join, 60)
                observed = await h.redis.get(result_key)
                assert process.exitcode == 0, observed
                assert json.loads(observed) == {"processed": 1, "model_calls": 0}
                process.close()
                process = None
                if index in {0, 2}:
                    assert await h.tasks.get(resumed.id) == terminal
                    if index == 2:
                        assert await h.tasks.get(second_loss_task.id) == second_terminal
                    assert await h.outbox.relay_once(queue) == 1
            process = None
            assert await queue.pending() == []
            assert int(await h.redis.get(f"{h.prefix}:native-resume-child-model-calls")) == 1
            successor, = [item for item in await h.tasks.list_session(h.session_id)
                if item.operation == "message_recover" and item.parent_task_id == resumed.id]
            if natural_expiry:
                assert successor == second_terminal
                replacement, = [item for item in await h.tasks.list_session(h.session_id)
                    if item.operation == "message_recover" and item.parent_task_id == successor.id]
                assert replacement.status == "completed" and replacement.result_status == "completed"
                recovered = stages.get(origin.id, h.session_id, include_continuations=True)
                assert [link.task_id for link in recovered.recoveries] == [successor.id, replacement.id]
                assert all(link.resume_phase == "pause_finalizing" for link in recovered.recoveries)
                assert recovered.source_manifest["runtime_result_asset"] == original_asset
                assert len([event for event in await h.store.list_events(h.session_id) if event.type == "turn.completed"]) == 1
            else:
                assert successor.status == "completed" and successor.result_status == "completed"
        else:
            await asyncio.to_thread(process.join, 60)
            child_result = await h.redis.get(result_key)
            assert process.exitcode == 0, child_result
            evidence = json.loads(child_result or "{}")
            assert evidence == {"processed": 1, "model_calls": 1}
        assert model.calls == 0
        assert await h.redis.get(f"{h.prefix}:native-resume-child-finalizer-calls") == ("2" if repeat_pause else "1")

        saved_task = await h.tasks.get(resumed.id)
        if kill_before_ack:
            assert saved_task == terminal
        else:
            assert saved_task.status == "completed" and saved_task.result_status == "completed"
        assert saved_task.operation == "manual_resume"
        assert saved_task.worker_id == "cross-process-native-resume"
        completed_session = await h.store.get_session(h.session_id)
        assert completed_session.status == SessionStatus.completed
        saved_stage = stages.get(origin.id, h.session_id, include_continuations=True)
        from src.schemas.framework_runtime_result import FrameworkRuntimeResultAsset
        from src.runtime.framework_finalization_projection import original_messages
        from src.infrastructure.storage_utils import make_json_safe

        completed_asset = FrameworkRuntimeResultAsset.model_validate(saved_stage.source_manifest["runtime_result_asset"])
        for original_message in original_messages(completed_asset):
            assert [make_json_safe(message) for message in completed_session.messages
                if message.id == original_message.id] == [make_json_safe(original_message)]
        assistant, = [message for message in completed_session.messages if message.id == completed_asset.assistant_message_id]
        assert assistant.content == "cross-process resume model call"
        if natural_expiry:
            assert completed_session.messages[-1] == later_message
            assert completed_session.messages.index(assistant) < completed_session.messages.index(later_message)
            assert await h.tasks.get(later_task.id) == later_task
            assert completed_session.metadata["unrelated_preference"] == "retain during recovery"
            assert [message for message in completed_session.messages if message.id == later_message.id] == [later_message]
            detail = await h.sessions.get_session(h.session_id)
            assert [entry["id"] for entry in detail.metadata["pending_input_queue"]] == [later_task.id]
            assert detail.control_state == "queued"
        else:
            assert completed_session.messages[-1] == assistant
        assert saved_stage.phase == "projected"
        if repeat_pause:
            tasks_before = await h.tasks.list_session(h.session_id)
            events_before = await h.store.list_events(h.session_id)
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {h.settings.database.postgres_task_outbox_table} ORDER BY id")
                outbox_before = cur.fetchall()
            async with httpx.AsyncClient(base_url=api_origin, timeout=20) as client:
                late = await client.post(f"/sessions/{h.session_id}/resume", json=resume_payload)
                assert late.status_code == 202, late.text
                assert late.json()["task"]["id"] == resumed.id
                assert late.json()["task"]["status"] == "recovery_required"
                conflict = await client.post(f"/sessions/{h.session_id}/resume",
                    json={**resume_payload, "reason": "different request with the same key"})
                assert conflict.status_code == 409, conflict.text
            assert await h.tasks.list_session(h.session_id) == tasks_before
            assert await h.store.list_events(h.session_id) == events_before
            assert await h.store.get_session(h.session_id) == completed_session
            assert stages.get(origin.id, h.session_id, include_continuations=True) == saved_stage
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT * FROM {h.settings.database.postgres_task_outbox_table} ORDER BY id")
                assert cur.fetchall() == outbox_before
            assert int(await h.redis.get(f"{h.prefix}:native-resume-child-model-calls")) == 1
            assert [item.task_id for item in saved_stage.pause_resumes] == [first_resume.id, resumed.id]
            assert await h.tasks.get(first_resume.id) == first_resume
            from src.runtime.framework_message_stages import validate_message_stage

            stale = saved_stage.model_dump(mode="json")
            stale["recoveries"][-1]["predecessor_task_id"] = first_resume.id
            with pytest.raises(FrameworkMessageStageRecoveryRequired):
                validate_message_stage(stale)
        preparation = saved_stage.source_manifest["pause_resume_graph_inputs"][resumed.id]
        assert (preparation["task_id"], preparation["attempt_id"]) == (resumed.id, saved_task.attempt_id)
        prepared_invocation = preparation["graph_input_asset"]
        assert prepared_invocation["runtime_preparation"]["identity"]["snapshot_id"] == saved_stage.pause_resumes[-1].intent.projection_identity.snapshot_id
        assert prepared_invocation["runtime_preparation"]["initial_state"]["event_log"][-1]["type"] == "turn.resumed"
        assert {key: value for key, value in prepared_invocation.items() if key not in {"runtime_preparation", "asset_sha256"}} == {
            key: value for key, value in original.model_dump(mode="json").items() if key not in {"runtime_preparation", "asset_sha256"}}
        assert saved_stage.source_manifest.get("runtime_result_asset", {}).get("task_id") == resumed.id
        assert "application_projection_commit" in saved_stage.source_manifest
        if kill_before_ack:
            if kill_before_asset:
                from src.schemas.framework_runtime_result import FrameworkRuntimeResultAsset

                sealed = FrameworkRuntimeResultAsset.model_validate(saved_stage.source_manifest["runtime_result_asset"])
                assert sealed.runtime_result == source_before.runtime_result
                assert sealed.task_id == resumed.id
                assert sealed.model_calls_sha256 == source_before.model_calls_sha256
                assert sealed.tool_jobs_sha256 == source_before.tool_jobs_sha256
            else:
                assert saved_stage.source_manifest["runtime_result_asset"] == asset_before
            if kill_before_commit:
                assert saved_stage.schema_version == 36
                assert saved_stage.recoveries[-1].resume_phase == "pause_finalizing"
            else:
                assert saved_stage.source_manifest["application_projection_commit"] == commit_before
                assert saved_stage.recoveries[-1].resume_phase == "settlement_only"
        if not kill_before_ack:
            from src.infrastructure.postgres_runtime import postgres_connect
            from src.runtime.framework_runtime_results import FrameworkRuntimeResults
            from src.schemas.framework_approval import approval_value_hash

            source_only = saved_stage.model_dump(mode="json")
            source_manifest = dict(source_only["source_manifest"])
            for key in ("runtime_result_asset", "application_projection_commit", "post_commit_memory_intent",
                "post_commit_memory_plan", "post_commit_memory_execution", "observation_projection_asset",
                "observation_projection_commits", "event_projection_commits", "snapshot_projection_commit"):
                source_manifest.pop(key, None)
            source_only.update(schema_version=36, phase="runtime_submitted", result_reference=None,
                owner_attempt_id=preparation["attempt_id"], owner_epoch=preparation["owner_epoch"],
                recoveries=[], source_manifest=source_manifest,
                source_sha256=approval_value_hash(source_manifest))
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"DELETE FROM {h.settings.database.postgres_snapshot_table} WHERE id=%s AND session_id=%s",
                    (prepared_invocation["runtime_preparation"]["identity"]["snapshot_id"], h.session_id))
                cur.execute(f"DELETE FROM {h.settings.database.postgres_event_table} WHERE session_id=%s "
                    "AND payload->>'turn_id'=%s AND type=ANY(%s)",
                    (h.session_id, h.binding.turn_id, ["snapshot.saved", "verification.completed",
                        "observations.persisted", "assistant.stream.completed", "assistant.response_generated",
                        "turn.completed"]))
                cur.execute(f"UPDATE {stages._table} SET record=%s::jsonb WHERE task_id=%s",
                    (json.dumps(source_only), origin.id))
            try:
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"SELECT task.id,task.parent_task_id,task.project_id::text AS task_project,task.user_message_id,"
                        f"root.id AS root_id,root.project_id::text AS root_project,root.user_message_id AS root_message "
                        f"FROM {h.settings.database.postgres_agent_task_table} task JOIN {h.settings.database.postgres_agent_task_table} root "
                        "ON root.id=%s WHERE task.id=%s", (origin.id, resumed.id))
                    producer_debug = cur.fetchone()
                assert (producer_debug["parent_task_id"], producer_debug["task_project"]) == (
                    producer_debug["root_id"], producer_debug["root_project"]), producer_debug
                read = await FrameworkRuntimeResults(h.tasks).read_completed_message(
                    h.binding, resumed.id, native_reader=adapter.open_native_reader)
                assert read.runtime_result.snapshot.id == prepared_invocation["runtime_preparation"]["identity"]["snapshot_id"]
                assert read.runtime_result.state["user_message"] == h.payload.content
            finally:
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"UPDATE {stages._table} SET record=%s::jsonb WHERE task_id=%s",
                        (saved_stage.model_dump_json(), origin.id))
            from src.runtime.postgres_runtime_owner import runtime_owner_table

            task_before = await h.tasks.get(resumed.id)
            sealed_completion = False
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"UPDATE {stages._table} SET record=%s::jsonb WHERE task_id=%s",
                    (json.dumps(source_only), origin.id))
                cur.execute(f"SELECT * FROM {runtime_owner_table(h.settings)} WHERE binding_id=%s",
                    (h.binding.binding_id,))
                owner_before = cur.fetchone()
                cur.execute(f"UPDATE {h.settings.database.postgres_agent_task_table} SET status='recovery_required', "
                    "error_code='execution_owner_expired', interrupt_requested=false WHERE id=%s", (resumed.id,))
                cur.execute(f"UPDATE {runtime_owner_table(h.settings)} SET execution_state='recovery_required', "
                    "expires_at=clock_timestamp()-interval '1 second' WHERE binding_id=%s", (h.binding.binding_id,))
            mutated_task = await h.tasks.get(resumed.id)
            assert mutated_task.status == "recovery_required" and mutated_task.error_code == "execution_owner_expired"
            try:
                from src.runtime.framework_message_recovery import FrameworkMessageRecovery

                try:
                    source_probe = await asyncio.to_thread(
                        FrameworkMessageRecovery(h.tasks)._ensure, resumed.id, inspect_original=True)
                except Exception as exc:
                    raise AssertionError(f"pause source admission failed: {type(exc).__name__}: {exc}") from exc
                assert source_probe.task_id == resumed.id
                original_read = await FrameworkRuntimeResults(h.tasks).read_completed_message(
                    h.binding, resumed.id, native_reader=adapter.open_native_reader)
                try:
                    sealed_probe = await asyncio.to_thread(
                        FrameworkMessageRecovery(h.tasks)._ensure, resumed.id, original=original_read)
                except Exception as exc:
                    raise AssertionError(f"pause source seal failed: {type(exc).__name__}: {exc}") from exc
                assert sealed_probe is not None
                sealed_successor = await h.tasks.ensure_framework_message_recovery(
                    resumed.id, native_reader=adapter.open_native_reader)
                assert sealed_successor is not None
                sealed_stage = stages.get(origin.id, h.session_id, include_continuations=True)
                assert "runtime_result_asset" in sealed_stage.source_manifest
                assert sealed_stage.recoveries[-1].resume_phase == "pause_finalizing"
                assert sealed_stage.source_manifest["runtime_result_asset"]["task_id"] == resumed.id
                assert await h.outbox.relay_once(queue) == 1
                process = multiprocessing.get_context("spawn").Process(
                    target=native_pause_resume_worker_process,
                    args=(h.settings, h.prefix, h.binding, result_key, None, False, None, True),
                )
                process.start()
                await asyncio.to_thread(process.join, 60)
                observed = await h.redis.get(result_key)
                assert process.exitcode == 0, observed
                assert json.loads(observed or "{}") == {"processed": 1, "model_calls": 0}
                process.close()
                process = None
                finished_successor = await h.tasks.get(sealed_successor.id)
                assert finished_successor.status == "completed" and finished_successor.result_status == "completed"
                assert stages.get(origin.id, h.session_id, include_continuations=True).phase == "projected"
                sealed_completion = True
            finally:
                if not sealed_completion:
                    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                        cur.execute(f"UPDATE {h.settings.database.postgres_agent_task_table} SET status=%s, "
                            "error_code=%s, interrupt_requested=false WHERE id=%s",
                            (task_before.status.value if hasattr(task_before.status, "value") else task_before.status,
                                task_before.error_code, resumed.id))
                        cur.execute(f"UPDATE {runtime_owner_table(h.settings)} SET execution_state=%s, expires_at=%s, "
                            "task_id=%s, attempt_id=%s, worker_id=%s, owner_token=%s WHERE binding_id=%s",
                            (owner_before["execution_state"], owner_before["expires_at"], owner_before["task_id"],
                                owner_before["attempt_id"], owner_before["worker_id"], owner_before["owner_token"], h.binding.binding_id))
                        cur.execute(f"UPDATE {stages._table} SET record=%s::jsonb WHERE task_id=%s",
                            (saved_stage.model_dump_json(), origin.id))
        async with provider.open() as reader:
            native_after = await reader.aget_tuple({"configurable": {
                "thread_id": h.binding.thread_id,
                "checkpoint_ns": h.binding.checkpoint_namespace,
            }})
            assert native_after is not None
            from src.runtime.framework_event_completion import CHECKPOINT_PREFIX_KEY, RuntimeCheckpointEventPrefix

            prefix = RuntimeCheckpointEventPrefix.model_validate(native_after.metadata[CHECKPOINT_PREFIX_KEY])
            assert prefix.graph_input_sha256 == prepared_invocation["asset_sha256"]
            assert (prefix.task_id, prefix.attempt_id, prefix.owner_epoch) == (
                preparation["task_id"], preparation["attempt_id"], preparation["owner_epoch"])
            initial_state = prepared_invocation["runtime_preparation"]["initial_state"]
            assert prefix.returned_event_offset == len(initial_state["event_log"]) - 1
            assert initial_state["context_bundle"][TERMINAL_EVENT_PREPARATION_KEY]["adapter_stage"] == "DA-E4"
            if kill_before_ack:
                assert native_after == native_before
        if natural_expiry:
            for identity in expired_identities:
                await reject_expired_native_writes(identity)
            async with provider.open() as reader:
                assert await reader.aget_tuple({"configurable": {
                    "thread_id": h.binding.thread_id, "checkpoint_ns": h.binding.checkpoint_namespace}}) == native_before
            assert await h.tasks.get(resumed.id) == terminal
            assert await h.tasks.get(second_loss_task.id) == second_terminal
            await control_stack.aclose()
            assert await h.outbox.relay_once(h.queue) == 1
            from tests.framework_worker_diagnostics import agent_worker_process

            process = multiprocessing.get_context("spawn").Process(target=agent_worker_process,
                args=(h.settings, h.prefix))
            process.start()
            await asyncio.to_thread(process.join, 60)
            assert process.exitcode == 0
            process.close()
            process = None
            finished_later = await h.tasks.get(later_task.id)
            assert finished_later.status == "completed" and finished_later.result_status == "completed"
            assert finished_later.worker_id == "separate-worker" and finished_later.attempt_no == 1
            assert finished_later.user_message_id == later_message.id
            assert finished_later.input["content"] == later_payload["content"]
            assert await h.queue.pending() == []
            legacy_session = await h.store.get_session(h.session_id)
            legacy_snapshot = await h.store.get_latest_snapshot(h.session_id)
            assert legacy_snapshot.stage == "completed" and legacy_snapshot.graph_state["turn_id"] == later_task.turn_id
            assert legacy_snapshot.id != completed_asset.runtime_result.snapshot.id
            assert legacy_session.metadata["control"]["last_turn_id"] == later_task.turn_id
            assert legacy_session.messages[-1].content == "worker-result"
            delivered, = [message for message in legacy_session.messages if message.id == later_message.id]
            assert delivered.content == later_message.content and delivered.role == later_message.role
            assert delivered.metadata["delivery_status"] == "completed" and delivered.metadata["context_eligible"] is True
            for original_message in original_messages(completed_asset):
                assert [make_json_safe(message) for message in legacy_session.messages
                    if message.id == original_message.id] == [make_json_safe(original_message)]
            for identity in expired_identities:
                await reject_expired_native_writes(identity)
            assert await h.tasks.get(later_task.id) == finished_later
            assert await h.tasks.get(resumed.id) == terminal
            assert await h.tasks.get(second_loss_task.id) == second_terminal
            assert legacy_session.metadata["unrelated_preference"] == "retain during recovery"
            stable_stage = stages.get(origin.id, h.session_id, include_continuations=True)
            stable_tasks = await h.tasks.list_session(h.session_id)
            stable_events = await h.store.list_events(h.session_id)
            # Re-deliver all three original commands through their real v2
            # stream after another runtime has completed the Session.
            for old_task in (resumed, second_terminal, replacement):
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table} WHERE event_key=%s",
                        (f"agent_turn:{old_task.id}",))
                    old_wire = cur.fetchone()["payload"]
                await queue.enqueue(old_wire)
                await h.redis.delete(result_key)
                process = multiprocessing.get_context("spawn").Process(target=native_pause_resume_worker_process,
                    args=(h.settings, h.prefix, h.binding, result_key, None, True))
                process.start()
                await asyncio.to_thread(process.join, 60)
                observed = await h.redis.get(result_key)
                assert process.exitcode == 0, observed
                assert json.loads(observed) == {"processed": 1, "model_calls": 0}
                process.close()
                process = None
                assert await h.store.get_session(h.session_id) == legacy_session
                assert await h.store.get_latest_snapshot(h.session_id) == legacy_snapshot
                assert await h.tasks.list_session(h.session_id) == stable_tasks
                assert await h.store.list_events(h.session_id) == stable_events
                assert stages.get(origin.id, h.session_id, include_continuations=True) == stable_stage
            assert await queue.pending() == []
            assert await h.redis.get(f"{h.prefix}:native-resume-child-model-calls") == "1"
            assert await h.redis.get(f"{h.prefix}:native-resume-child-finalizer-calls") == "2"
            api_origin = await control_stack.enter_async_context(native_pause_control_api(h))
            async with httpx.AsyncClient(base_url=api_origin, timeout=20) as client:
                late_after_legacy = await client.post(f"/sessions/{h.session_id}/resume", json=resume_payload)
            assert late_after_legacy.status_code == 202, late_after_legacy.text
            assert late_after_legacy.json()["task"]["id"] == resumed.id
            assert late_after_legacy.json()["task"]["status"] == "recovery_required"
            assert late_after_legacy.json()["session"]["messages"][-1]["content"] == "worker-result"
            assert await h.store.get_session(h.session_id) == legacy_session
            assert await h.store.list_events(h.session_id) == stable_events
            assert await h.tasks.list_session(h.session_id) == stable_tasks
            async with provider.open() as reader:
                assert await reader.aget_tuple({"configurable": {
                    "thread_id": h.binding.thread_id, "checkpoint_ns": h.binding.checkpoint_namespace}}) == native_before
    finally:
        if process is not None and process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 10)
        await control_stack.aclose()
        await provider.close()
        await queue.close()
        await waiting.aclose()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {h.settings.deep_agents.checkpoint_schema} CASCADE")
