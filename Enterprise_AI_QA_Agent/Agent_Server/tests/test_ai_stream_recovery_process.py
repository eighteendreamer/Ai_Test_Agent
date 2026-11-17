"""Complete original recovery composition cannot resend an unreturned load."""
import pytest

from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import live
from tests.test_ai_stream_case_process import (
    test_killed_sdk_worker_preserves_unknown_or_reads_one_committed_result as run_killed_case,
)
from tests.test_framework_chat_models import TRANSPORTS


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("window", ["inflight", "after_load_return"])
async def test_original_recovery_observes_expiry_once_and_refuses_unreturned_load(
        formal_harness, tmp_path, transport, window):
    await run_killed_case(formal_harness, tmp_path, transport, window, recovery_probe=True)
