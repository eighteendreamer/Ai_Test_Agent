from __future__ import annotations

from copy import deepcopy
from types import SimpleNamespace

import pytest

from src.modes.api_testing_mode.contracts import STATE_METADATA_KEY as API_STATE_KEY
from src.modes.api_testing_mode.runtime import ApiTestingModeRuntime
from src.modes.performance_testing_mode.contracts import STATE_METADATA_KEY as PERFORMANCE_STATE_KEY
from src.modes.performance_testing_mode.runtime import PerformanceTestingModeRuntime
from src.modes.security_testing_mode.contracts import STATE_METADATA_KEY as SECURITY_STATE_KEY
from src.modes.security_testing_mode.runtime import SecurityTestingModeRuntime


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("mode_key", "state_key", "runtime_factory"),
    [
        ("api_testing", API_STATE_KEY, lambda: ApiTestingModeRuntime(api_docs_service=None)),
        ("performance_testing", PERFORMANCE_STATE_KEY, PerformanceTestingModeRuntime),
        ("security_testing", SECURITY_STATE_KEY, SecurityTestingModeRuntime),
    ],
)
@pytest.mark.parametrize("corruption", ["invalid_bundle", "invalid_shape", "invalid_model"])
async def test_invalid_persisted_mode_state_requires_reconciliation_without_overwrite(
    mode_key, state_key, runtime_factory, corruption, caplog
):
    secret_marker = "PRIVATE_PERSISTED_STATE_MUST_NOT_BE_RETURNED"
    if corruption == "invalid_bundle":
        bundle = secret_marker
    else:
        invalid_state = secret_marker if corruption == "invalid_shape" else {
            "phase": "unknown_phase",
            "request": "not-a-persisted-request-model",
            "private_marker": secret_marker,
        }
        bundle = {state_key: invalid_state}
    original = deepcopy(bundle)
    context = SimpleNamespace(
        session_id=f"session-{mode_key}",
        turn_id="turn-invalid-state",
        trace_id="trace-invalid-state",
        user_message="continue the existing run",
        context_bundle=bundle,
    )
    runtime = runtime_factory()

    async def unexpected_advance(*_args, **_kwargs):
        raise AssertionError("invalid persisted state must not enter phase advancement")

    runtime._advance = unexpected_advance
    result = await runtime.handle(
        {"objective": "continue the existing run", "target_url": "http://127.0.0.1:18080/"},
        context,
    )

    assert result["status"] == "recovery_required"
    assert result["ok"] is False
    assert result["reason_code"] == "persisted_state_invalid"
    assert bundle == original
    assert secret_marker not in str(result)
    assert secret_marker not in caplog.text
    assert "mode_state_restore_rejected" in caplog.text
