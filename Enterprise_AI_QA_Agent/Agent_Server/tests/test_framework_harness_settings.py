from __future__ import annotations

import asyncio
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_runtime import fresh_runtime_harness
from tests.test_framework_approval_graph_input import prepared_approval_runtime, approval_input
from tests.test_framework_approval_continuation import claim_decision
from src.runtime.framework_approval_journal import FrameworkApprovalRecoveryRequired
from tests.test_framework_approval_continuation import service
from tests.test_framework_graph_input_asset import prepared_graph_input
from tests.test_runtime_binding_persistence import make_binding
from src.schemas.framework_approval import approval_value_hash
from src.schemas.framework_harness_settings import FrameworkHarnessSettings, HARNESS_SETTINGS_KEY
from src.schemas.framework_graph_input import parse_graph_input_asset


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_approval_runtime", [{}, {"harness_options": {
    "read_only_filesystem_enabled": True, "cognitive_planning_enabled": True, "cognitive_subagents_enabled": True}}],
    indirect=True, ids=["original-disabled", "original-enabled"])
@pytest.mark.parametrize("changed", ["numeric", "topology", "pending"])
async def test_approval_uses_original_limits_instead_of_current_worker_settings(prepared_approval_runtime, changed):
    h = prepared_approval_runtime
    stage = h.stages.get(h.initial_task_id, h.session_id)
    asset = parse_graph_input_asset(stage.source_manifest["graph_input_asset"])
    assert stage.schema_version == asset.required_message_stage_version == 32
    settings = asset.harness_settings
    original = settings.adapter_options()
    if changed == "pending":
        def corrupt(metadata):
            for context in (metadata["pending_turn"]["context_bundle"],
                metadata["pending_turn"]["graph_state"]["context_bundle"]):
                context[HARNESS_SETTINGS_KEY]["max_subagent_calls_per_turn"] = 999
        await h.store.mutate_metadata(h.session_id, corrupt)
    else:
        for name, value in original.items():
            if (type(value) is bool) == (changed == "topology"):
                setattr(h.runtime, "_deep_agent_" + name, not value if type(value) is bool else value + 10)
    task = await claim_decision(h)
    execute = h.runtime._deep_agent_bound_runtime_adapter.execute
    observed = []

    async def inspect(request):
        actual = {name: getattr(request, name) for name in original}
        assert actual == original, "Approval changed the original Turn's cognitive limits"
        assert callable(request.on_subagent_event) == settings.cognitive_subagents_enabled
        observed.append(actual)
        return await execute(request)

    h.runtime._deep_agent_bound_runtime_adapter.execute = inspect
    monitor = asyncio.create_task(asyncio.Event().wait())
    try:
        result = await h.sessions.execute_claimed_approval(task, ownership_monitor=monitor)
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
    assert observed == [original] and result.session.status.value == "waiting_approval"
    saved = h.stages.get(h.initial_task_id, h.session_id).source_manifest["approval_graph_inputs"][task.id]
    continuation_asset = parse_graph_input_asset(saved["graph_input_asset"])
    assert continuation_asset.harness_settings == settings
    assert continuation_asset.feature_flags["framework_pause_version"] == asset.feature_flags["framework_pause_version"]


@pytest.mark.asyncio
async def test_approval_cannot_replace_consistently_rehashed_harness_settings(prepared_approval_runtime):
    h = prepared_approval_runtime
    task = await claim_decision(h)
    original = h.stages.get(h.initial_task_id, h.session_id)
    raw = approval_input(h, task)
    for context in (raw["context"], raw["runtime_preparation"]["initial_state"]["context_bundle"]):
        context[HARNESS_SETTINGS_KEY]["max_subagent_calls_per_turn"] += 1
    changed = parse_graph_input_asset(rehash(raw))
    with pytest.raises(FrameworkApprovalRecoveryRequired, match="original Harness settings"):
        await service(h).record_graph_input(task.runtime_owner, task.reference_id,
            task.input["decision_id"], changed.model_dump(mode="json"))
    assert h.stages.get(h.initial_task_id, h.session_id) == original
    assert h.adapter_requests == h.effects == []


@pytest.mark.asyncio
async def test_approval_cannot_downgrade_original_pause_topology(prepared_approval_runtime):
    h = prepared_approval_runtime
    task = await claim_decision(h)
    original = h.stages.get(h.initial_task_id, h.session_id)
    raw = approval_input(h, task)
    from src.schemas.framework_graph_input import FRAMEWORK_PAUSE_VERSION_KEY

    raw["feature_flags"].pop(FRAMEWORK_PAUSE_VERSION_KEY)
    for context in (raw["context"], raw["runtime_preparation"]["initial_state"]["context_bundle"]):
        context.pop(FRAMEWORK_PAUSE_VERSION_KEY, None)
    changed = parse_graph_input_asset(rehash(raw))
    with pytest.raises(FrameworkApprovalRecoveryRequired, match="original pause topology"):
        await service(h).record_graph_input(task.runtime_owner, task.reference_id,
            task.input["decision_id"], changed.model_dump(mode="json"))
    assert h.stages.get(h.initial_task_id, h.session_id) == original
    assert h.adapter_requests == h.effects == []


def original_asset(*, cognitive=False, binding=None):
    settings = FrameworkHarnessSettings(pilot_stage="DA-E4", read_only_filesystem_enabled=cognitive,
        read_only_max_file_size_mb=7, read_only_max_output_chars=9000, cognitive_planning_enabled=cognitive,
        cognitive_subagents_enabled=cognitive, max_subagent_calls_per_turn=2,
        subagent_model_call_limit=4, subagent_tool_call_limit=8)
    raw = prepared_graph_input(binding or make_binding("session", "turn"), "trace").model_dump(mode="json")
    raw["context"][HARNESS_SETTINGS_KEY] = settings.model_dump()
    raw["runtime_preparation"]["initial_state"]["context_bundle"][HARNESS_SETTINGS_KEY] = settings.model_dump()
    raw["feature_flags"].update(harness_settings_version=1, read_only_filesystem=cognitive,
        cognitive_planning=cognitive, cognitive_subagents=cognitive, governed_tools=True)
    return raw


def rehash(raw):
    raw["asset_sha256"] = approval_value_hash({key: value for key, value in raw.items() if key != "asset_sha256"})
    return raw


CHILD_PAUSE = "framework_subagent_pause_version"


def with_child_pause(raw, version=1):
    for data in (raw["feature_flags"], raw["context"], raw["runtime_preparation"]["initial_state"]["context_bundle"]):
        data["framework_pause_version"] = 1
        data[CHILD_PAUSE] = version
    return rehash(raw)


@pytest.mark.parametrize("enabled", [False, True])
def test_original_child_pause_topology_is_versioned_before_claim(enabled):
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    raw = with_child_pause(original_asset(cognitive=True))
    if not enabled:
        for data in (raw["feature_flags"], raw["context"], raw["runtime_preparation"]["initial_state"]["context_bundle"]):
            del data[CHILD_PAUSE]
    original = parse_graph_input_asset(rehash(raw))
    assert original.required_message_stage_version == (61 if enabled else 32)
    old = FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=60)
    if enabled:
        with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
            old.require_message_stage(original.required_message_stage_version)
    else:
        old.require_message_stage(original.required_message_stage_version)
    source = RuntimeCheckpointSource(binding=original.runtime_preparation.identity.binding, owner_epoch=1,
        task_id="task", attempt_id="attempt", worker_id="worker")
    graph = DeepAgentRuntimeAdapter(model_resolver=None).native_schema(original, source=source, saver=None)
    child = graph.native_subagent_schema("code-review-researcher")
    for name in ("framework_pause.before_model", "framework_pause.after_model"):
        assert name in graph.get_graph().nodes
        assert (name in child.get_graph().nodes) is enabled


@pytest.mark.parametrize("change", ["bool", "unknown", "no_root", "no_settings", "disabled", "context", "state"])
def test_child_pause_requires_consistent_prepared_cognitive_graph(change):
    raw = with_child_pause(original_asset(cognitive=change != "disabled"),
        {"bool": True, "unknown": 2}.get(change, 1))
    state = raw["runtime_preparation"]["initial_state"]["context_bundle"]
    if change == "no_root":
        for data in (raw["feature_flags"], raw["context"], state):
            del data["framework_pause_version"]
    elif change == "no_settings":
        del raw["feature_flags"]["harness_settings_version"]
    elif change == "context":
        del raw["context"][CHILD_PAUSE]
    elif change == "state":
        state[CHILD_PAUSE] = True
    with pytest.raises(ValueError, match="Subagent pause"):
        parse_graph_input_asset(rehash(raw))


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared_approval_runtime", [{"harness_options": {
    "read_only_filesystem_enabled": True, "cognitive_subagents_enabled": True}}], indirect=True)
async def test_approval_cannot_upgrade_child_pause_topology(prepared_approval_runtime):
    h = prepared_approval_runtime
    task = await claim_decision(h)
    original = h.stages.get(h.initial_task_id, h.session_id)
    changed = parse_graph_input_asset(with_child_pause(approval_input(h, task)))
    with pytest.raises(FrameworkApprovalRecoveryRequired, match="original pause topology"):
        await service(h).record_graph_input(task.runtime_owner, task.reference_id,
            task.input["decision_id"], changed.model_dump(mode="json"))
    assert h.stages.get(h.initial_task_id, h.session_id) == original
    assert h.adapter_requests == h.effects == []


def test_retained_approval_cannot_upgrade_child_pause_even_on_stage_61():
    from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired, validate_message_stage
    from src.schemas.framework_message_stage import FrameworkMessageStage

    child = with_child_pause(original_asset(cognitive=True))
    initial = deepcopy(child)
    for data in (initial["feature_flags"], initial["context"], initial["runtime_preparation"]["initial_state"]["context_bundle"]):
        del data[CHILD_PAUSE]
    binding = parse_graph_input_asset(rehash(initial)).runtime_preparation.identity.binding
    decision = dict(approval_id="approval", decision_id="decision", continue_from_checkpoint=False)
    child["runtime_preparation"]["initial_state"].setdefault("event_log", []).append(
        {"type": "turn.resumed", "payload": decision})
    manifest = {"binding_fingerprint": binding.fingerprint, "graph_input_asset": initial,
        "approval_graph_inputs": {"resume": dict(task_id="resume", attempt_id="attempt", owner_epoch=1,
            graph_input_asset=rehash(child), **decision)}}
    now = datetime.now(timezone.utc)
    stage = FrameworkMessageStage(schema_version=61, task_id="initial", binding_id=binding.binding_id,
        input_sha256="a" * 64, user_message_id="user", phase="runtime_submitted", source_manifest=manifest,
        source_sha256=approval_value_hash(manifest), execution_request={}, execution_sha256=approval_value_hash({}),
        created_at=now, updated_at=now)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="original pause topology"):
        validate_message_stage(stage.model_dump(mode="json"))


@pytest.mark.parametrize("field,value", [("max_subagent_calls_per_turn", 0), ("subagent_model_call_limit", -1),
    ("subagent_tool_call_limit", True), ("read_only_max_file_size_mb", "7"), ("read_only_max_output_chars", 1.5),
    ("cognitive_planning_enabled", "true"), ("schema_version", 2), ("schema_version", True), ("unknown", 1)])
def test_harness_settings_reject_invalid_or_unknown_semantics(field, value):
    raw = original_asset()["context"][HARNESS_SETTINGS_KEY]
    raw[field] = value
    with pytest.raises(ValueError):
        FrameworkHarnessSettings.model_validate(raw)


@pytest.mark.parametrize("changed", ["context", "preparation", "topology", "version", "missing"])
def test_frozen_harness_requires_same_actual_input_preparation_and_topology(changed):
    raw = original_asset()
    if changed == "context":
        raw["context"][HARNESS_SETTINGS_KEY]["subagent_tool_call_limit"] += 1
    elif changed == "preparation":
        raw["runtime_preparation"]["initial_state"]["context_bundle"][HARNESS_SETTINGS_KEY]["subagent_model_call_limit"] += 1
    elif changed == "topology":
        raw["feature_flags"]["cognitive_subagents"] = True
    elif changed == "version":
        raw["feature_flags"]["harness_settings_version"] = True
    else:
        raw["context"].pop(HARNESS_SETTINGS_KEY)
    with pytest.raises(ValueError):
        parse_graph_input_asset(rehash(raw))


def test_old_asset_does_not_acquire_harness_semantics_from_arbitrary_context():
    raw = original_asset()
    raw["feature_flags"].pop("harness_settings_version")
    parsed = parse_graph_input_asset(rehash(raw))
    assert parsed.harness_settings is None and parsed.required_message_stage_version == 12


@pytest.mark.parametrize("feature_version,context_version", [(1, None), (None, 1), (1, True)])
def test_framework_pause_topology_must_match_its_frozen_runtime_preparation(feature_version, context_version):
    from src.schemas.framework_graph_input import FRAMEWORK_PAUSE_VERSION_KEY

    raw = original_asset()
    state_context = raw["runtime_preparation"]["initial_state"]["context_bundle"]
    if feature_version is None:
        raw["feature_flags"].pop(FRAMEWORK_PAUSE_VERSION_KEY, None)
    else:
        raw["feature_flags"][FRAMEWORK_PAUSE_VERSION_KEY] = feature_version
    if context_version is None:
        state_context.pop(FRAMEWORK_PAUSE_VERSION_KEY, None)
    else:
        state_context[FRAMEWORK_PAUSE_VERSION_KEY] = context_version
    with pytest.raises(ValueError, match="pause topology"):
        parse_graph_input_asset(rehash(raw))


def test_new_format_is_rejected_by_old_worker_before_claim():
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred

    asset = parse_graph_input_asset(rehash(original_asset()))
    current = FrameworkWorkerCapabilities("a" * 64, True)
    current.require_message_stage(asset.required_message_stage_version)
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=28).require_message_stage(
            asset.required_message_stage_version)
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        current.require_message_stage(current.message_stage_max_version + 1)


def test_memory_embedding_receipt_format_requires_v30_reader_before_claim():
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred

    current = FrameworkWorkerCapabilities("a" * 64, True)
    current.require_message_stage(30)
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=29).require_message_stage(30)


@pytest.mark.parametrize("cognitive", [False, True])
def test_source_only_schema_uses_exact_original_harness_options(monkeypatch, cognitive):
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    original = parse_graph_input_asset(rehash(original_asset(cognitive=cognitive)))
    source = RuntimeCheckpointSource(binding=original.runtime_preparation.identity.binding, owner_epoch=1,
        task_id="task", attempt_id="attempt", worker_id="worker")
    adapter = DeepAgentRuntimeAdapter(model_resolver=None)
    configure = adapter._configure_harness
    observed = []

    def capture(model, **kwargs):
        observed.append(deepcopy(kwargs))
        return configure(model, **kwargs)

    monkeypatch.setattr(adapter, "_configure_harness", capture)
    adapter.native_schema(original, source=source, saver=None)
    assert {name: observed[0][name] for name in original.harness_settings.adapter_options()} == original.harness_settings.adapter_options()
    assert observed[0]["_schema_only"] is True


def test_native_subagent_schema_rebuilds_only_the_frozen_child_topology():
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter, DeepAgentRuntimeError
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    original = parse_graph_input_asset(rehash(original_asset(cognitive=True)))
    source = RuntimeCheckpointSource(binding=original.runtime_preparation.identity.binding, owner_epoch=1,
        task_id="task", attempt_id="attempt", worker_id="worker")
    adapter = DeepAgentRuntimeAdapter(model_resolver=None)

    child = adapter.native_subagent_schema(original, source=source,
        subagent_type="code-review-researcher")
    assert "model" in child.get_graph().nodes
    assert "tools" in child.get_graph().nodes

    disabled = parse_graph_input_asset(rehash(original_asset()))
    disabled_source = RuntimeCheckpointSource(
        binding=disabled.runtime_preparation.identity.binding, owner_epoch=1,
        task_id="task", attempt_id="attempt", worker_id="worker")
    with pytest.raises(DeepAgentRuntimeError, match="frozen topology"):
        adapter.native_subagent_schema(disabled, source=disabled_source,
            subagent_type="code-review-researcher")
    with pytest.raises(DeepAgentRuntimeError, match="frozen child identity"):
        adapter.native_subagent_schema(original, source=source, subagent_type="foreign-agent")


def test_native_root_schema_exposes_only_its_frozen_child_schema_factory():
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    original = parse_graph_input_asset(rehash(original_asset(cognitive=True)))
    source = RuntimeCheckpointSource(binding=original.runtime_preparation.identity.binding, owner_epoch=1,
        task_id="task", attempt_id="attempt", worker_id="worker")
    graph = DeepAgentRuntimeAdapter(model_resolver=None).native_schema(
        original, source=source, saver=None)
    child_factory = getattr(graph, "native_subagent_schema", None)

    assert callable(child_factory), "The pending reader needs the original dynamic-child schema selector"
    child = child_factory("code-review-researcher")
    assert "model" in child.get_graph().nodes and "tools" in child.get_graph().nodes


def test_native_schema_rebuilds_the_original_framework_pause_topology():
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter
    from src.runtime.framework_message_stages import validate_message_stage
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.task_deferred import TaskDeferred
    from src.schemas.framework_message_stage import FrameworkMessageStage
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    from src.schemas.framework_graph_input import FRAMEWORK_PAUSE_VERSION_KEY

    raw = original_asset()
    raw["runtime_preparation"]["initial_state"]["context_bundle"][FRAMEWORK_PAUSE_VERSION_KEY] = 1
    raw["context"][FRAMEWORK_PAUSE_VERSION_KEY] = 1
    raw["feature_flags"]["framework_pause_version"] = 1
    original = parse_graph_input_asset(rehash(raw))
    assert original.required_message_stage_version == 32
    current_reader = FrameworkWorkerCapabilities("a" * 64, True)
    assert current_reader.message_stage_max_version == 63
    current_reader.require_message_stage(34)
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=33).require_message_stage(34)
    source = RuntimeCheckpointSource(binding=original.runtime_preparation.identity.binding, owner_epoch=1,
        task_id="task", attempt_id="attempt", worker_id="worker")

    graph = DeepAgentRuntimeAdapter(model_resolver=None).native_schema(original, source=source, saver=None)

    nodes = set(graph.get_graph().nodes)
    assert "framework_pause.before_model" in nodes
    assert "framework_pause.after_model" in nodes

    binding = original.runtime_preparation.identity.binding
    manifest = {"binding_fingerprint": binding.fingerprint,
        "graph_input_asset": original.model_dump(mode="json")}
    now = datetime.now(timezone.utc)
    stage = FrameworkMessageStage(schema_version=32, task_id="pause-task", binding_id=binding.binding_id,
        input_sha256="a" * 64, user_message_id="pause-user", phase="runtime_submitted",
        source_manifest=manifest, source_sha256=approval_value_hash(manifest), execution_request={},
        execution_sha256=approval_value_hash({}), created_at=now, updated_at=now)
    serialized_stage = validate_message_stage(stage.model_dump(mode="json")).model_dump(mode="json")
    assert current_reader.require_message_stage_format(serialized_stage).schema_version == 32
    with pytest.raises(TaskDeferred, match="framework_message_stage_unavailable"):
        FrameworkWorkerCapabilities("a" * 64, True, message_stage_max_version=31).require_message_stage_format(
            serialized_stage)


@pytest.mark.parametrize("version", [True, 2])
def test_native_pause_topology_requires_an_explicit_supported_version(version):
    raw = original_asset()
    raw["feature_flags"]["framework_pause_version"] = version
    with pytest.raises(ValueError, match="Framework pause"):
        parse_graph_input_asset(rehash(raw))
