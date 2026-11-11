"""Actual isolated main/CLI startup; no AppContainer or queue doubles."""
import json
import os
from types import SimpleNamespace

import pytest

from src.core.config import get_settings, DeepAgentsConfig
from src.core.config import FrameworkMessageSubmissionPolicy
from src.runtime.controlled_case_settlement_recovery import ControlledCaseSettlementRecovery
from tests.test_execution_worker_cli import isolated_runtime, child_environment
from tests.test_framework_release_binding import current_source_release


def test_recovery_rejects_ambiguous_fixed_reader_and_delivery_factory():
    with pytest.raises(ValueError, match="either.*reader.*factory"):
        ControlledCaseSettlementRecovery(SimpleNamespace(_settings=get_settings()),
            controlled_case_reader=object(), controlled_case_reader_factory=lambda **kwargs: object())


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires explicit isolated Redis and real local PostgreSQL/MySQL")
@pytest.mark.parametrize("mode", ["lifespan", "cli"])
async def test_real_main_and_cli_install_original_approval_ports_with_writers_off(tmp_path, mode):
    async with isolated_runtime(tmp_path) as (settings, processes, queue, objects, owned):
        settings.deep_agents.enabled = True
        settings.deep_agents.checkpoint_enabled = True
        settings.deep_agents.new_turns_enabled = False
        settings.deep_agents.governed_tools_enabled = True
        settings.deep_agents.release_store = None
        settings.deep_agents.release_reference = None
        settings.deep_agents.controlled_case_execution_enabled = False
        processes.env = child_environment(settings)
        child = processes.start("case-composition-" + mode, "-m", "tests.controlled_case_main_composition_ports", mode)
        code = await processes.wait(child, timeout=120)
        assert code == 0, "Actual main/CLI composition failed; see preserved child stdout/stderr"
        output = (tmp_path / ("case-composition-" + mode + ".stdout")).read_text(encoding="utf-8")
        reports = [json.loads(line) for line in output.splitlines() if line.startswith('{"mode":')]
        assert len(reports) == 1 and reports[0]["mode"] == mode
        assert reports[0]["all_formal_writers_off"] and reports[0]["delivery_scoped_readers"]
        assert owned == [], "Composition must not upload business objects or invoke a target"


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires explicit isolated Redis and real local PostgreSQL/MySQL")
@pytest.mark.parametrize("mode", ["lifespan", "cli"])
async def test_real_main_and_cli_capture_case_policy_without_enabling_any_writer(tmp_path, mode, current_source_release):
    async with isolated_runtime(tmp_path) as (settings, processes, queue, objects, owned):
        settings.deep_agents.enabled = True
        settings.deep_agents.checkpoint_enabled = True
        settings.deep_agents.new_turns_enabled = False
        settings.deep_agents.governed_tools_enabled = True
        settings.deep_agents.release_store = current_source_release[0]
        reference = tmp_path / "case-composition-reference.json"
        reference.write_text(current_source_release[1].model_dump_json(), encoding="utf-8")
        settings.deep_agents.release_reference = reference
        settings.deep_agents.message_submission_policy = None
        settings.deep_agents.controlled_case_execution_enabled = False
        settings.deep_agents.controlled_case_submission_policy = FrameworkMessageSubmissionPolicy(
            checkpoint_namespace="case-composition:v2", max_calls=8, max_tokens=100_000, deadline_seconds=300)
        processes.env = child_environment(settings)
        child = processes.start("configured-case-composition-" + mode,
            "-m", "tests.controlled_case_main_composition_ports", mode, "configured")
        code = await processes.wait(child, timeout=120)
        assert code == 0, "Actual configured main/CLI composition failed; see preserved child stdout/stderr"
        output = (tmp_path / ("configured-case-composition-" + mode + ".stdout")).read_text(encoding="utf-8")
        reports = [json.loads(line) for line in output.splitlines() if line.startswith('{"mode":')]
        assert len(reports) == 1 and reports[0]["mode"] == mode
        assert reports[0]["all_formal_writers_off"] and reports[0]["explicit_initial_policy_captured"]
        assert reports[0]["formal_initial_shares_original_stores_and_runtime"]
        assert not reports[0]["initial_policy_unconfigured"] and owned == []


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires explicit isolated Redis and real local PostgreSQL/MySQL")
@pytest.mark.parametrize("mode", ["lifespan", "cli"])
async def test_real_main_and_cli_keep_explicit_execution_when_new_admission_is_closed(tmp_path, mode, current_source_release):
    async with isolated_runtime(tmp_path) as (settings, processes, queue, objects, owned):
        reference = tmp_path / "case-execution-reference.json"
        reference.write_text(current_source_release[1].model_dump_json(), encoding="utf-8")
        settings.deep_agents = DeepAgentsConfig(**{**settings.deep_agents.model_dump(),
            "enabled": True, "checkpoint_enabled": True, "new_turns_enabled": False, "governed_tools_enabled": True,
            "release_store": current_source_release[0], "release_reference": reference,
            "controlled_case_execution_enabled": True, "message_submission_policy": None,
            "controlled_case_submission_policy": None})
        processes.env = child_environment(settings)
        child = processes.start("execution-case-composition-" + mode,
            "-m", "tests.controlled_case_main_composition_ports", mode, "execution")
        code = await processes.wait(child, timeout=120)
        assert code == 0, "Actual execution-profile main/CLI composition failed; see preserved child stdout/stderr"
        output = (tmp_path / ("execution-case-composition-" + mode + ".stdout")).read_text(encoding="utf-8")
        reports = [json.loads(line) for line in output.splitlines() if line.startswith('{"mode":')]
        assert len(reports) == 1 and reports[0]["mode"] == mode
        assert reports[0]["explicit_case_execution_enabled"] and not reports[0]["all_formal_writers_off"]
        assert reports[0]["initial_policy_unconfigured"] and reports[0]["formal_initial_shares_original_stores_and_runtime"]
        assert owned == [], "Execution-profile composition is not permission to upload objects or invoke a target"
