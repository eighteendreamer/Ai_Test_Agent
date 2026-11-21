"""Native environment facts come from an existing SDK session, never page claims."""
from copy import deepcopy
import json
import platform
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from src.application.context.mcp_runtime_service import MCPRuntimeService
from src.application.runtime.python_playwright_cli import PythonPlaywrightCliRuntime
from src.core.config import get_settings
from src.registry.tools import ToolRegistry
from src.schemas.browser_environment import BrowserEnvironmentObservation
from tests.test_python_playwright_lifecycle import settings


def existing_session():
    browser_type = SimpleNamespace(name="chromium")
    browser = SimpleNamespace(version="133.0.1", browser_type=browser_type, is_connected=lambda: True)
    page = SimpleNamespace(viewport_size={"width": 1280, "height": 720},
        is_closed=lambda: False, evaluate=AsyncMock(side_effect=AssertionError("Page JavaScript is not native evidence")))
    return SimpleNamespace(name="existing", browser=browser, native_browser_type=browser_type,
        launch_channel="chrome", context=SimpleNamespace(browser=browser), page=page,
        allocation=None, stop_requested=False, persistent=False)


@pytest.mark.asyncio
async def test_environment_of_missing_session_never_starts_or_navigates(tmp_path):
    runtime = PythonPlaywrightCliRuntime(settings())
    runtime._ensure_session = AsyncMock(side_effect=AssertionError("An observation cannot launch"))
    result = await runtime.run("missing", ["environment"], tmp_path, raw=True)
    assert result["exit_code"] == 1
    assert "requires an existing browser session" in result["stderr"]
    runtime._ensure_session.assert_not_awaited()
    assert runtime._sessions == {} and not (tmp_path / ".playwright-cli").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("browser_available", [True, False])
async def test_environment_reads_native_sdk_and_keeps_unknown_version_explicit(tmp_path, browser_available):
    runtime = PythonPlaywrightCliRuntime(settings())
    session = existing_session()
    if not browser_available:
        session.context.browser = None
    runtime._sessions["existing"] = session
    runtime._ensure_session = AsyncMock(side_effect=AssertionError("An observation cannot launch"))
    result = await runtime.run("existing", ["environment"], tmp_path, raw=True)
    assert result["exit_code"] == 0, result["stderr"]
    observed = result["browser_environment"]
    assert json.loads(result["stdout"]) == observed and "result" not in result
    assert observed["implementation_version"] == "browser-environment-observation-v1"
    assert observed["scope"] == "native_browser_environment_observation_only"
    assert observed["execution_authority"] is False and observed["acquisition"] == "native_sdk"
    assert observed["session_name"] == "existing"
    assert observed["browser_type"] == "chromium" and observed["launch_channel"] == "chrome"
    assert observed["browser_version"] == ("133.0.1" if browser_available else None)
    assert observed["viewport"] == {"width": 1280, "height": 720}
    assert observed["os_system"] == platform.system() and observed["os_release"] == platform.release()
    assert observed["allocation"] is None
    assert runtime._sessions["existing"] is session
    session.page.evaluate.assert_not_awaited()
    runtime._ensure_session.assert_not_awaited()
    result["browser_environment"]["viewport"]["width"] = 1
    assert session.page.viewport_size["width"] == 1280


@pytest.mark.asyncio
async def test_browser_control_projects_only_runtime_environment_and_preserves_old_outputs(tmp_path):
    config = get_settings().model_copy(deep=True)
    config.storage.artifact_root_dir = str(tmp_path)
    registry = SimpleNamespace(get=lambda key: SimpleNamespace(
        enabled=True, capabilities=["browser-control"], name="Browser"))
    service = MCPRuntimeService(registry, config)
    native = {"implementation_version": "fixture-native", "browser_type": "chromium"}
    async def run(*_args, **_kwargs):
        return {"exit_code": 0, "stdout": "native fixture", "stderr": "", "artifacts": [],
            "browser_environment": deepcopy(native)}
    service._playwright_cli.run = run
    context = {"session_id": "session", "turn_id": "turn"}
    result = await service.call("browser", "browser-control", {
        "action": "command", "args": ["environment"], "browser_environment": {"browser_type": "forged"},
    }, context)
    assert result["browser_environment"] == native and "result" not in result
    async def old(*_args, **_kwargs):
        return {"exit_code": 0, "stdout": "legacy fixture", "stderr": "", "artifacts": []}
    service._playwright_cli.run = old
    legacy = await service.call("browser", "browser-control", {
        "action": "command", "args": ["snapshot"], "browser_environment": {"browser_type": "forged"},
    }, context)
    assert "browser_environment" not in legacy and "result" not in legacy
    await service.close()


def test_browser_control_registry_declares_environment_as_native_observation():
    tool = ToolRegistry().get("browser-control")
    assert "browser_environment" in tool.output_schema
    assert "environment" in tool.input_schema["properties"]["command"]["description"]


@pytest.mark.parametrize("authority", [True, 0, 1])
def test_environment_observation_cannot_grant_execution_authority(authority):
    with pytest.raises(ValidationError):
        BrowserEnvironmentObservation.model_validate({
            "observed_at": "2026-11-21T00:00:00Z", "session_name": "existing",
            "browser_type": "chromium", "browser_version": None, "launch_channel": None,
            "os_system": "fixture", "os_release": "fixture", "viewport": None, "allocation": None,
            "execution_authority": authority,
        })
