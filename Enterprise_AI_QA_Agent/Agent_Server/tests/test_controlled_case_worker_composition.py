"""Actual isolated main/CLI startup; no AppContainer or queue doubles."""
import json
import os
from types import SimpleNamespace

import pytest

from src.core.config import get_settings
from src.runtime.controlled_case_settlement_recovery import ControlledCaseSettlementRecovery
from tests.test_execution_worker_cli import isolated_runtime, child_environment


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
        processes.env = child_environment(settings)
        child = processes.start("case-composition-" + mode, "-m", "tests.controlled_case_main_composition_ports", mode)
        code = await processes.wait(child, timeout=120)
        assert code == 0, "Actual main/CLI composition failed; see preserved child stdout/stderr"
        output = (tmp_path / ("case-composition-" + mode + ".stdout")).read_text(encoding="utf-8")
        reports = [json.loads(line) for line in output.splitlines() if line.startswith('{"mode":')]
        assert len(reports) == 1 and reports[0]["mode"] == mode
        assert reports[0]["all_formal_writers_off"] and reports[0]["delivery_scoped_readers"]
        assert owned == [], "Composition must not upload business objects or invoke a target"
