"""Reviewed AI criteria reach original dual owners, Assessment and settlement."""
import pytest

from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import live
from tests.test_ai_stream_controlled_case import (
    test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
)
from tests.test_framework_chat_models import TRANSPORTS


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("expected", ["pass", "fail"])
async def test_frozen_ai_sla_drives_original_formal_result_and_duplicate_ack(formal_harness, tmp_path, expected, transport):
    await run_formal(formal_harness, tmp_path, transport, "approved",
        frozen_sla={"schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0,
            "max_ttft_p95_ms": 60_000 if expected == "pass" else 0}, expected_report_verdict=expected)
