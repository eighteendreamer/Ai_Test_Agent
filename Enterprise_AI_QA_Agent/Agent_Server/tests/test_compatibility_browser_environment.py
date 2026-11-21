"""Requirement matching is a pure comparison, distinct from execution or a matrix."""
from datetime import datetime, timezone

import pytest

from src.application.compatibility.browser_environment import evaluate_browser_environment
from src.modes.compatibility_testing_mode.contracts import EnvironmentSpec
from src.schemas.browser_environment import BrowserEnvironmentObservation


def native_environment():
    return BrowserEnvironmentObservation(observed_at=datetime.now(timezone.utc), session_name="native",
        browser_type="chromium", browser_version="133.0.1", launch_channel="chrome",
        os_system="Windows", os_release="11", viewport={"width": 1111, "height": 777},
        allocation={"allocation_id": "allocation", "generation": 1, "lease_namespace": "owned", "host_id": "logical-host"})


@pytest.mark.parametrize("requirements,status", [
    ({}, "matched"),
    ({"browser": "CHROMIUM", "os": "windows", "os_version": "11", "browser_version": "133.0.1",
        "automation_driver": "playwright"}, "matched"),
    ({"browser": "firefox"}, "mismatched"), ({"browser_version": "134.0.0"}, "mismatched"),
    ({"browser_version": "latest"}, "unverifiable"), ({"browser_version": ">=130"}, "unverifiable"),
    ({"device": "desktop"}, "unverifiable"), ({"browser": "Chrome"}, "unverifiable"),
    ({"os": "Linux"}, "mismatched"), ({"os_version": "10"}, "mismatched"),
    ({"viewport": "800x600"}, "mismatched"), ({"provider": "android_browser"}, "mismatched"),
    ({"automation_driver": "selenium"}, "mismatched"),
    ({"automation_driver": "playwright_or_appium"}, "unverifiable"),
])
def test_native_requirements_preserve_definite_mismatch_and_unknown_meaning(requirements, status):
    plan = EnvironmentSpec.model_validate({"name": "native", "provider": "local_browser",
        "browser": "chromium", "viewport": "1111x777", **requirements})
    native = native_environment()
    before = plan.model_dump(mode="json"), native.model_dump(mode="json")
    result = evaluate_browser_environment(plan, native)
    assert result["environment_status"] == status
    assert result["environment_verified"] is (status == "matched")
    assert result["environment_checks"]
    assert (plan.model_dump(mode="json"), native.model_dump(mode="json")) == before


@pytest.mark.parametrize("field", ["browser_version", "viewport"])
def test_unknown_native_field_cannot_satisfy_an_explicit_requirement(field):
    plan = EnvironmentSpec(name="native", provider="local_browser", browser="chromium",
        browser_version="133.0.1", viewport="1111x777")
    native = native_environment().model_copy(update={field: None})
    result = evaluate_browser_environment(plan, native)
    assert result["environment_status"] == "unverifiable" and result["environment_verified"] is False
