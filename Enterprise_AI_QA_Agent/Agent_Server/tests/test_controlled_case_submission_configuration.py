"""Server-only initial policy and original main composition, no writer activation."""
import ast
import json
from dataclasses import fields
from pathlib import Path

import pytest

from src.application.orchestration.framework_submission_service import FrameworkReleaseSubmissionLoader
from src.core.config import DeepAgentsConfig
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.schemas.framework_release import FrameworkReleaseReference
from tests.test_framework_submission_configuration import POLICY, REFERENCE


def configured(tmp_path, **changes):
    values = dict(enabled=True, checkpoint_enabled=True, release_store=tmp_path,
        release_reference=tmp_path / "reference.json", controlled_case_submission_policy=dict(POLICY))
    return DeepAgentsConfig(**{**values, **changes})


def load(config, caps, **registries):
    return FrameworkReleaseSubmissionLoader.from_configuration(config, caps, runtime_kind="langgraph",
        **{**dict(agent_registry=None, model_registry=None), **registries})


def capabilities():
    # Configuration unit boundary: this is not an installed release verifier.
    return FrameworkWorkerCapabilities("a" * 64, True,
        release_reference=FrameworkReleaseReference.model_validate(REFERENCE))


def test_default_case_policy_is_absent_and_cannot_borrow_the_message_policy(tmp_path):
    assert DeepAgentsConfig().model_dump().get("controlled_case_submission_policy") is None
    assert load(DeepAgentsConfig(), None) is None
    config = configured(tmp_path, controlled_case_submission_policy=None, message_submission_policy=dict(POLICY))
    assert load(config, capabilities()) is None
    message = FrameworkReleaseSubmissionLoader.from_configuration(config, capabilities(),
        agent_registry=None, model_registry=None)
    assert message.runtime_kind == "deepagents"


@pytest.mark.parametrize("changes", [{"checkpoint_namespace": ""}, {"checkpoint_namespace": " "},
    {"max_calls": 0}, {"max_calls": 100_001}, {"max_tokens": 0}, {"max_tokens": 1_000_000_000_001},
    {"deadline_seconds": 0}, {"deadline_seconds": float("inf")}, {"deadline_seconds": float("nan")},
    {"future_policy": "private-case-policy"}])
def test_case_policy_uses_the_existing_strict_limits(tmp_path, changes):
    with pytest.raises(ValueError):
        configured(tmp_path, controlled_case_submission_policy={**POLICY, **changes})


@pytest.mark.parametrize("missing", list(POLICY))
def test_case_policy_requires_every_limit_without_invented_defaults(tmp_path, missing):
    with pytest.raises(ValueError):
        configured(tmp_path, controlled_case_submission_policy={key: value for key, value in POLICY.items() if key != missing})


@pytest.mark.parametrize("changes", [{"enabled": False}, {"checkpoint_enabled": False},
    {"release_store": None, "release_reference": None}])
def test_case_policy_requires_enabled_checkpoint_runtime_and_release(tmp_path, changes):
    with pytest.raises(ValueError):
        configured(tmp_path, **changes)


@pytest.mark.parametrize("new_turns", [False, True])
def test_case_and_message_materials_capture_independent_policy_with_all_writers_off(tmp_path, new_turns):
    config = configured(tmp_path, new_turns_enabled=new_turns,
        message_submission_policy={**POLICY, "checkpoint_namespace": "message-only", "max_calls": 3})
    caps, agents, models = capabilities(), object(), object()
    loader = load(config, caps, agent_registry=agents, model_registry=models)
    message = FrameworkReleaseSubmissionLoader.from_configuration(config, caps, agent_registry=agents, model_registry=models)
    assert loader.runtime_kind == "langgraph" and message.runtime_kind == "deepagents"
    assert loader.release_store == tmp_path and loader.release_reference is caps.release_reference
    assert loader.agent_registry is agents and loader.model_registry is models
    assert {key: getattr(loader, key) for key in POLICY} == POLICY
    assert message.checkpoint_namespace == "message-only" and message.max_calls == 3
    config.pilot_mode_keys.append("api_testing")
    assert loader.mode_keys == message.mode_keys == frozenset({"code_review"})
    assert config.new_turns_enabled is new_turns
    assert all(not getattr(caps, field.name) for field in fields(caps)
        if field.name.startswith("controlled_case") and field.name.endswith("_available"))


@pytest.mark.parametrize("kind", ["missing", "unbound", "unavailable"])
def test_case_factory_requires_verified_release_without_leaking_material_paths(tmp_path, kind, caplog):
    config = configured(tmp_path)
    caps = None if kind == "missing" else FrameworkWorkerCapabilities("a" * 64,
        kind != "unavailable", release_reference=None if kind == "unbound" else
        FrameworkReleaseReference.model_validate(REFERENCE))
    with pytest.raises(ValueError, match="^Configured framework controlled case submission failed$"):
        load(config, caps)
    record, = [row for row in caplog.records if row.message == "framework_submission_configuration_failed"]
    assert record.error_type == "ValueError" and record.runtime_kind == "langgraph" and record.exc_info is None
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {"error_type": "ValueError", "runtime_kind": "langgraph"}
    assert str(tmp_path) not in caplog.text


def test_environment_loads_case_policy_without_message_or_writer_enablement(monkeypatch, tmp_path):
    from pydantic_settings import BaseSettings
    from src.core.config import Settings

    class Probe(BaseSettings):
        deep_agents: DeepAgentsConfig
        model_config = Settings.model_config

    for key, value in {"ENABLED": "true", "CHECKPOINT_ENABLED": "true", "NEW_TURNS_ENABLED": "false",
        "RELEASE_STORE": str(tmp_path), "RELEASE_REFERENCE": str(tmp_path / "reference.json"),
        **{"CONTROLLED_CASE_SUBMISSION_POLICY__" + key.upper(): str(value) for key, value in POLICY.items()}}.items():
        monkeypatch.setenv("DEEP_AGENTS__" + key, value)
    config = Probe(_env_file=None, deep_agents={}).deep_agents
    assert config.controlled_case_submission_policy.model_dump() == {**POLICY, "graph_input_reservation_version": 1}
    assert config.message_submission_policy is None and not config.new_turns_enabled


def test_main_composes_original_initial_runtime_stores_and_dispatcher_once():
    tree = ast.parse((Path(__file__).resolve().parents[1] / "src/main.py").read_text(encoding="utf-8-sig"))
    calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)]
    def named(name):
        result = [node for node in calls if isinstance(node.func, ast.Name) and node.func.id == name]
        assert len(result) == 1, f"main must compose exactly one {name}"
        return {item.arg: ast.unparse(item.value) for item in result[0].keywords}
    assert named("ControlledCaseAdmission") == dict(run_store="test_run_store", case_store="test_case_store", task_store="agent_task_store")
    submission = named("ControlledCaseSubmission")
    assert submission == dict(run_service="test_run_service", test_case_service="test_case_service",
        session_service="session_service", session_store="store", admission="controlled_case_admission",
        runtime="controlled_case_runtime", submission_loader=(
            "FrameworkReleaseSubmissionLoader.from_configuration(settings.deep_agents, app.state.framework_worker_capabilities, "
            "agent_registry=agent_registry, model_registry=model_registry, runtime_kind='langgraph')"))
    assert named("AgentTaskDispatcher")["controlled_case_submission"] == "controlled_case_submission"
    installed = [node for node in calls if isinstance(node.func, ast.Attribute)
        and node.func.attr == "set_controlled_case_initial_dispatcher"]
    assert len(installed) == 1 and ast.unparse(installed[0]) == (
        "test_run_execution_service.set_controlled_case_initial_dispatcher(app.state.agent_task_dispatcher)")
