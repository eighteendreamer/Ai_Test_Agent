"""Official four-protocol queries consume actual PG API Jobs in the original case."""
import pytest

from src.modes.compatibility_testing_mode.contracts import CompatibilityCase
from tests.test_compatibility_api_execution import api_case, target
from tests.test_compatibility_query_controlled_case import (
    pytestmark, harness, reviewed_domain, formal_harness, matrix_plan, TRANSPORTS, run_native_query,
)


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("scenario", ["http200", "http503", "forged-checks"])
async def test_native_fixed_api_query_consumes_real_pg_evidence_and_frozen_assertions(
        formal_harness, tmp_path, target, transport, scenario):
    url, requests, status = target
    status[0] = 200 if scenario == "http200" else 503
    plan = matrix_plan()
    plan.cases = [CompatibilityCase.model_validate(api_case(url, key)) for key in ("launch", "navigation")]
    await run_native_query(formal_harness, tmp_path, transport, "reported", plan=plan,
        api_response_status=status[0], target_requests=requests, forged_checks=scenario == "forged-checks")
