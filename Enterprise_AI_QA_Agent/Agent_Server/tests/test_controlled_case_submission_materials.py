"""Explicit LangGraph materials using the real release verifier and registries.

Configuration storage is an in-memory double. No DB, model request, graph,
queue or domain target is used by this module; release files are actual bytes.
"""
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.application.orchestration.framework_submission_service import FrameworkReleaseSubmissionLoader
from src.registry.agents import AgentRegistry
from src.registry.models import ModelRegistry
from src.runtime.framework_worker_capabilities import FRAMEWORK_RUNTIME_VERSION, FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.agent_task import AgentTaskCommand
from src.schemas.model_config import ModelInvocationParameters
from src.schemas.session import ExecutionRequest
from tests.test_framework_model_admission import model_configuration
from tests.test_framework_release_binding import current_source_release, prepare_submission


@pytest.mark.parametrize("runtime_kind", ["deepagents", "langgraph"])
@pytest.mark.parametrize("version", [1, 2])
def test_release_preparer_freezes_explicit_graph_input_rule_without_changing_limits(
        current_source_release, runtime_kind, version):
    prepared = prepare_submission(current_source_release, runtime_kind=runtime_kind,
        graph_input_reservation_version=version)
    assert prepared.binding.runtime_kind == runtime_kind
    assert prepared.model_budget.schema_version == {1: 2, 2: 3}[version]
    assert prepared.model_budget.graph_input_reservation_version == version
    assert (prepared.model_budget.max_calls, prepared.model_budget.max_tokens) == (8, 100_000)
    caps = FrameworkWorkerCapabilities.from_release(*current_source_release, deepagents_available=True)
    caps.require_model_ledger_format("budget", prepared.model_budget.model_dump(mode="json"))


@pytest.mark.parametrize("version", [True, False, "2", 2.0, None, 0, 3])
def test_preparer_rejects_unknown_or_coerced_graph_input_rule_before_material_reads(tmp_path, monkeypatch, caplog, version):
    from src.runtime import framework_submission_preparation as module

    def forbidden(*args):
        pytest.fail("Invalid budget selection must fail before the release probe")
    monkeypatch.setattr(module, "require_installed_release", forbidden)
    with pytest.raises(ValueError, match="^Framework release submission preparation failed$"):
        prepare_submission((tmp_path, {}), graph_input_reservation_version=version)
    rows = [row for row in caplog.records if row.message == "framework_submission_preparation_failed"]
    assert len(rows) == 1 and rows[0].status == "budget_policy"
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime_kind", ["deepagents", "langgraph"])
async def test_loader_forwards_explicit_graph_input_rule_to_original_preparer(current_source_release, runtime_kind):
    from src.schemas.session import ExecutionRequest

    loader = replace(make_loader(current_source_release, [model_configuration()], []),
        runtime_kind=runtime_kind, graph_input_reservation_version=2)
    session = SimpleNamespace(id="explicit-budget-session", preferred_model=None)
    request = ExecutionRequest(session_id=session.id, turn_id="explicit-budget-turn", trace_id="budget-trace",
        user_message="frozen objective", normalized_input="frozen objective", mode_key="code_review", model_key="primary")
    command = AgentTaskCommand(task_id="explicit-budget-task", session_id=session.id, turn_id=request.turn_id,
        request_id="budget-request", trace_id=request.trace_id)
    prepared = await loader(session, request, command)
    assert prepared.binding.runtime_kind == runtime_kind and prepared.model_budget.schema_version == 3
    assert prepared.model_budget.graph_input_reservation_version == 2
    assert (prepared.model_budget.max_calls, prepared.model_budget.max_tokens) == (8, 100_000)


@pytest.mark.parametrize("provider,transport", [
    ("openai", "openai_chat_completions"), ("openai", "openai_responses"),
    ("anthropic", "anthropic_messages"), ("google", "google_gemini_generate_content"),
])
def test_explicit_langgraph_materials_preserve_release_budget_and_native_model_protocol(
        current_source_release, provider, transport):
    from src.runtime.framework_release_archive import verify_release

    config = model_configuration(provider=provider, transport=transport)
    original = ModelInvocationParameters.from_configuration(config)
    prepared = prepare_submission(current_source_release, runtime_kind="langgraph",
        model_configurations={config.key: config})
    selected, budget = prepared.binding, prepared.model_budget
    manifest = verify_release(*current_source_release)
    assert selected.runtime_kind == "langgraph" and selected.runtime_version == FRAMEWORK_RUNTIME_VERSION
    assert selected.state_schema_version == 2 and selected.thread_id == selected.turn_id
    assert selected.release_reference == current_source_release[1]
    assert selected.prompt_version == selected.skill_version == "release:" + selected.release_reference.archive_sha256
    assert selected.tool_schema_version == "sha256:" + manifest.files["release/tools.json"].sha256
    assert selected.dependency_lock_sha256 == manifest.files["uv.lock"].sha256
    assert budget.schema_version == 2 and budget.model_configurations == {config.key: original}
    assert (selected.model_provider, selected.model_transport, selected.model_config_fingerprint) == (
        original.provider, original.transport, original.fingerprint)
    assert budget.max_calls == 8 and budget.max_tokens == 100_000
    config.temperature = .9
    assert budget.model_configurations[config.key] == original
    assert "synthetic-private-material" not in budget.model_dump_json()

    readers = FrameworkWorkerCapabilities.from_release(*current_source_release, deepagents_available=True)
    readers.require_runtime_artifact(selected)
    with pytest.raises(TaskDeferred, match="framework_runtime_kind_unavailable"):
        readers.require(selected, operation="case_execute")
    replace(readers, controlled_case_available=True).require(selected, operation="case_execute")
    assert not readers.controlled_case_available and not readers.controlled_case_settlement_available


@pytest.mark.parametrize("runtime_kind", ["legacy", "private-future-engine", "", None, True])
def test_invalid_runtime_selection_is_visible_before_any_material_probe(tmp_path, monkeypatch, caplog, runtime_kind):
    from src.runtime import framework_submission_preparation as module

    def forbidden(*args):
        pytest.fail("Invalid runtime must fail before the release probe")
    monkeypatch.setattr(module, "require_installed_release", forbidden)
    with pytest.raises(ValueError, match="^Framework release submission preparation failed$") as caught:
        prepare_submission((tmp_path, {}), runtime_kind=runtime_kind)
    rows = [row for row in caplog.records if row.message == "framework_submission_preparation_failed"]
    assert len(rows) == 1 and rows[0].status == "runtime" and rows[0].exc_info is None
    assert caught.value.__suppress_context__ and "private-future-engine" not in caplog.text
    assert not list(tmp_path.iterdir())


def make_loader(source_release, active, reads):
    def list_active():
        reads.append("list")
        return list(active)
    def get_active(key):
        reads.append(key)
        return next(config for config in active if config.key == key)
    store = SimpleNamespace(list_active=list_active, get_active=get_active, get_default_active=lambda: active[0])
    return FrameworkReleaseSubmissionLoader(release_store=source_release[0], release_reference=source_release[1],
        agent_registry=AgentRegistry(), model_registry=ModelRegistry(store), mode_keys=frozenset({"code_review"}),
        checkpoint_namespace="controlled-materials:v2", max_calls=8, max_tokens=100_000, deadline_seconds=300,
        runtime_kind="langgraph")


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ["explicit", "auto", "session_preference"])
async def test_existing_loader_can_prepare_langgraph_without_caching_current_model_material(
        current_source_release, selection):
    primary, secondary = model_configuration(), model_configuration(key="secondary")
    active, reads = [primary], []
    loader = make_loader(current_source_release, active, reads)
    session = SimpleNamespace(id="new-case-session", preferred_model="primary" if selection == "session_preference" else None)
    request = ExecutionRequest(session_id=session.id, turn_id="formal-turn", trace_id="material-trace",
        user_message="frozen formal objective", normalized_input="frozen formal objective", mode_key="code_review",
        model_key={"explicit": "primary", "auto": "auto", "session_preference": None}[selection])
    command = AgentTaskCommand(task_id="formal-material-task", session_id=session.id, turn_id=request.turn_id,
        request_id="material-request", trace_id=request.trace_id)
    first = await loader(session, request, command)
    assert first.binding.runtime_kind == "langgraph" and first.binding.runtime_version == FRAMEWORK_RUNTIME_VERSION
    assert first.binding.session_id == session.id and first.binding.turn_id == command.turn_id
    assert first.binding.created_at == command.created_at and first.model_budget.max_calls == 8
    assert first.model_budget.root_configuration(first.binding.model_config_fingerprint).key == primary.key
    before, count = first.model_budget.model_dump_json(), len(reads)
    active[:] = [secondary]
    second = await loader(session, request.model_copy(update={"model_key": "auto"}),
        command.model_copy(update={"task_id": "next-formal-material-task"}))
    assert second.binding.runtime_kind == "langgraph" and len(reads) > count
    assert second.model_budget.root_configuration(second.binding.model_config_fingerprint).key == secondary.key
    assert first.model_budget.model_dump_json() == before and first.binding.binding_id != second.binding.binding_id


@pytest.mark.asyncio
async def test_langgraph_loader_does_not_load_material_for_a_mode_outside_its_explicit_scope(current_source_release):
    active, reads = [model_configuration()], []
    loader = make_loader(current_source_release, active, reads)
    assert await loader(None, SimpleNamespace(mode_key="api_testing"), None) is None
    assert reads == []


@pytest.mark.parametrize("archive", ["missing", "corrupt"])
def test_langgraph_preparation_keeps_original_archive_failure_without_engine_fallback(
        current_source_release, tmp_path, caplog, archive):
    store = tmp_path / "missing-or-corrupt-store"
    store.mkdir()
    reference = current_source_release[1]
    if archive == "corrupt":
        (store / (reference.archive_sha256 + ".zip")).write_bytes(b"invalid test archive")
    with pytest.raises(ValueError, match="^Framework release submission preparation failed$"):
        prepare_submission((store, reference), runtime_kind="langgraph")
    rows = [row for row in caplog.records if row.message == "framework_submission_preparation_failed"]
    assert len(rows) == 1 and rows[0].status == "release" and rows[0].exc_info is None
    assert "synthetic-private-material" not in caplog.text
