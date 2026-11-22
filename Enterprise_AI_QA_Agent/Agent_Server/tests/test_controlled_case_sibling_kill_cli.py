"""H03's original production B is killed after parking, before Redis ACK."""
import pytest

from tests.test_framework_release_binding import current_source_release
from tests import test_controlled_case_sibling_cli as sibling


pytestmark = sibling.pytestmark


@pytest.mark.parametrize("a_decision", ["approved", "denied"])
@pytest.mark.parametrize("transport", sibling.SIBLING_TRANSPORTS)
async def test_killed_original_b_only_acks_its_parked_result_before_a(
        tmp_path, current_source_release, a_decision, transport):
    await sibling.test_live_b_accepts_a_without_parallel_graph_or_repeated_effect(
        tmp_path, current_source_release, a_decision, transport, boundary="before_b_ack")
