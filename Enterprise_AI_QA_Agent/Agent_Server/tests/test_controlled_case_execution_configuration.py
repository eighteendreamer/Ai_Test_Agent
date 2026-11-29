"""Explicit installed case execution capability; defaults and admission stay separate."""
from contextlib import asynccontextmanager
from dataclasses import fields
import json
from types import SimpleNamespace

import pytest

from src.core.config import DeepAgentsConfig
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.framework_release import FrameworkReleaseReference
from tests.test_agent_v2_worker_contract import binding
from tests.test_framework_submission_configuration import REFERENCE


def configured(tmp_path, **changes):
    reference = tmp_path / "case-execution-reference.json"
    reference.write_text(json.dumps(REFERENCE), encoding="utf-8")
    return DeepAgentsConfig(**{**dict(enabled=True, checkpoint_enabled=True, governed_tools_enabled=True,
        release_store=tmp_path, release_reference=reference, new_turns_enabled=False,
        controlled_case_execution_enabled=True), **changes})


def original_capabilities(**changes):
    return FrameworkWorkerCapabilities(**{**dict(dependency_lock_sha256="a" * 64, deepagents_available=True,
        release_reference=FrameworkReleaseReference.model_validate(REFERENCE)), **changes})


def case_binding(caps):
    return binding(runtime_kind="langgraph", dependency_lock_sha256=caps.dependency_lock_sha256,
        release_reference=caps.release_reference)


def case_writers(caps):
    # Repark references are an admission/read-only compatibility surface. The
    # formal execution policy deliberately keeps their settlement writer off;
    # do not treat those historical parking capabilities as case execution
    # writers when checking the configured contract.
    excluded = {"controlled_case_repark_admission_available",
        "controlled_case_repark_writer_available"}
    return {field.name: getattr(caps, field.name) for field in fields(caps)
        if field.name.startswith("controlled_case") and field.name.endswith("_available")
        and field.name not in excluded}


@pytest.mark.parametrize("probe", ["ai_stream_main_composition_ports.py", "controlled_case_main_composition_ports.py"])
@pytest.mark.parametrize("enabled", [False, True])
def test_standalone_composition_probe_classifies_exact_execution_writers_and_keeps_repark_off(probe, enabled):
    from pathlib import Path
    import runpy

    functions = runpy.run_path(Path(__file__).with_name(probe), run_name="composition_contract_probe")
    caps = original_capabilities().with_controlled_case_execution(enabled=enabled, governed_tools_enabled=True)
    assert functions["case_writers"](caps) == case_writers(caps)
    assert caps.controlled_case_repark_admission_available is False
    assert caps.controlled_case_repark_writer_available is False


def test_default_configuration_and_artifact_never_enable_formal_execution():
    assert DeepAgentsConfig().model_dump().get("controlled_case_execution_enabled") is False
    caps = FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    assert not any(case_writers(caps).values())
    with pytest.raises(TaskDeferred, match="framework_runtime_kind_unavailable"):
        caps.require(case_binding(caps), operation="case_execute")


@pytest.mark.parametrize("changes", [{"enabled": False}, {"checkpoint_enabled": False},
    {"governed_tools_enabled": False}, {"release_store": None, "release_reference": None}])
def test_explicit_execution_requires_checkpoint_governance_and_configured_release(tmp_path, changes):
    with pytest.raises(ValueError):
        configured(tmp_path, **changes)


@pytest.mark.parametrize("new_turns", [False, True])
def test_verified_configuration_enables_the_complete_existing_case_contract_without_new_admission(
        tmp_path, monkeypatch, new_turns, caplog):
    config = configured(tmp_path, new_turns_enabled=new_turns)
    original, checked = original_capabilities(), []
    def verified(store, reference, *, deepagents_available):
        checked.append((store, reference, deepagents_available))
        return original
    monkeypatch.setattr(FrameworkWorkerCapabilities, "from_release", verified)
    caplog.set_level("INFO", logger="src.runtime.framework_worker_capabilities")
    caps = FrameworkWorkerCapabilities.from_configuration(config)
    assert checked == [(tmp_path, REFERENCE, True)]
    caps.require(case_binding(caps), operation="case_execute")
    caps.require(case_binding(caps), operation="case_approval")
    assert case_writers(caps) and all(case_writers(caps).values())
    assert not any(case_writers(original).values()) and caps is not original
    assert {field.name: getattr(caps, field.name) for field in fields(caps) if field.name not in case_writers(caps)} == {
        field.name: getattr(original, field.name) for field in fields(original) if field.name not in case_writers(original)}
    assert config.new_turns_enabled is new_turns
    assert config.message_submission_policy is config.controlled_case_submission_policy is None
    record, = [row for row in caplog.records if row.message == "framework_controlled_case_execution_configured"]
    assert record.runtime_kind == "langgraph" and record.framework_release_sha256 == REFERENCE["archive_sha256"]
    assert str(tmp_path) not in caplog.text


def test_disabled_profile_returns_the_same_verified_reader_without_inferring_writers(tmp_path):
    config = configured(tmp_path, controlled_case_execution_enabled=False)
    caps = original_capabilities()
    actual = caps.with_controlled_case_execution(enabled=config.controlled_case_execution_enabled,
        governed_tools_enabled=config.governed_tools_enabled)
    assert actual is caps and not any(case_writers(actual).values())


@pytest.mark.parametrize("changes,governed", [({"release_reference": None}, True),
    ({"deepagents_available": False}, True), ({}, False)])
def test_direct_cli_policy_cannot_grant_execution_without_its_verified_runtime_and_governance(changes, governed):
    caps = original_capabilities(**changes)
    with pytest.raises(ValueError, match="Controlled case execution requires verified release, checkpoint runtime and tool governance"):
        caps.with_controlled_case_execution(enabled=True, governed_tools_enabled=governed)
    assert not any(case_writers(caps).values())


def test_preflight_uses_one_configuration_snapshot_across_source_verification(tmp_path, monkeypatch):
    config = configured(tmp_path)
    def verified(*args, **kwargs):
        config.governed_tools_enabled = False
        return original_capabilities()
    monkeypatch.setattr(FrameworkWorkerCapabilities, "from_release", verified)
    caps = FrameworkWorkerCapabilities.from_configuration(config)
    caps.require(case_binding(caps), operation="case_execute")
    assert all(case_writers(caps).values()) and not config.governed_tools_enabled


def test_nested_environment_keeps_execution_independent_of_new_turn_admission(monkeypatch, tmp_path):
    from pydantic_settings import BaseSettings
    from src.core.config import Settings

    class Probe(BaseSettings):
        deep_agents: DeepAgentsConfig
        model_config = Settings.model_config
    for key, value in {"ENABLED": "true", "CHECKPOINT_ENABLED": "true", "GOVERNED_TOOLS_ENABLED": "true",
        "CONTROLLED_CASE_EXECUTION_ENABLED": "true", "NEW_TURNS_ENABLED": "false",
        "RELEASE_STORE": str(tmp_path), "RELEASE_REFERENCE": str(tmp_path / "reference.json")}.items():
        monkeypatch.setenv("DEEP_AGENTS__" + key, value)
    config = Probe(_env_file=None, deep_agents={}).deep_agents
    assert config.controlled_case_execution_enabled and not config.new_turns_enabled
    assert config.controlled_case_submission_policy is None


def test_mutated_unconfigured_execution_cannot_silently_fall_back_to_a_reader(monkeypatch):
    config = DeepAgentsConfig(enabled=True, checkpoint_enabled=True, governed_tools_enabled=True)
    config.controlled_case_execution_enabled = True
    def forbidden(*args, **kwargs):
        pytest.fail("An explicit execution request without a release must fail before artifact fallback")
    monkeypatch.setattr(FrameworkWorkerCapabilities, "from_artifact", forbidden)
    with pytest.raises(ValueError, match="^Configured framework release preflight failed$"):
        FrameworkWorkerCapabilities.from_configuration(config)


def test_rejected_release_cannot_publish_an_execution_capability(tmp_path, monkeypatch, caplog):
    config = configured(tmp_path)
    def rejected(*args, **kwargs):
        raise ValueError("private-source-verification-detail")
    monkeypatch.setattr(FrameworkWorkerCapabilities, "from_release", rejected)
    caplog.set_level("INFO", logger="src.runtime.framework_worker_capabilities")
    with pytest.raises(ValueError, match="^Configured framework release preflight failed$"):
        FrameworkWorkerCapabilities.from_configuration(config)
    assert not any(row.message == "framework_controlled_case_execution_configured" for row in caplog.records)
    assert "private-source-verification-detail" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["configuration", "command_line"])
async def test_real_cli_applies_the_same_captured_execution_policy_for_both_release_entries(tmp_path, monkeypatch, source):
    """Actual CLI, explicit lifespan/queue/Worker doubles; no task execution proof."""
    from src.cli import run_agent_v2_worker as cli
    config = configured(tmp_path)
    settings = SimpleNamespace(deep_agents=config, database=SimpleNamespace(redis_url="redis://unused"),
        orchestration=SimpleNamespace(agent_task_v2_stream="case-config:v2", agent_task_v2_consumer_group="case-config",
            redis_task_socket_timeout_seconds=1, redis_task_retention_seconds=60,
            redis_task_retention_interval_seconds=10, redis_task_retention_batch_size=10))
    captured, checked, closed = [], [], []
    def verified(store, reference, *, deepagents_available):
        checked.append((store, reference, deepagents_available))
        config.governed_tools_enabled = False
        return original_capabilities()
    @asynccontextmanager
    async def lifespan(app):
        assert len(checked) == 1
        yield
    class Queue:
        def __init__(self, *args, **kwargs): self.stream = kwargs["stream"]
        async def connect(self): pass
        async def close(self): closed.append("queue")
    class Worker:
        @classmethod
        def from_settings(cls, queue, **kwargs): return cls()
        async def run_once(self):
            caps, = captured
            caps.require(case_binding(caps), operation="case_execute")
            caps.require(case_binding(caps), operation="case_approval")
            assert all(case_writers(caps).values())
            return 0
        def stop(self): closed.append("worker")
    app = SimpleNamespace(state=SimpleNamespace(agent_task_dispatcher=SimpleNamespace(
        set_framework_capabilities=captured.append)), router=SimpleNamespace(lifespan_context=lifespan))
    monkeypatch.setattr(cli, "get_settings", lambda: settings)
    monkeypatch.setattr(cli, "app", app)
    monkeypatch.setattr(cli, "RedisTaskQueue", Queue)
    monkeypatch.setattr(cli, "RedisTaskWorker", Worker)
    monkeypatch.setattr(FrameworkWorkerCapabilities, "from_release", verified)
    options = dict(release_store=tmp_path, release_reference=config.release_reference) if source == "command_line" else {}
    await cli._run(once=True, worker_id="case-config-worker", **options)
    assert checked == [(tmp_path, REFERENCE, True)] and closed == ["worker", "queue"]
    assert not config.governed_tools_enabled and config.new_turns_enabled is False
