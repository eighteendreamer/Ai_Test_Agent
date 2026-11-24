"""Missing live-test Redis configuration must not allocate any resources."""
import pytest
from types import SimpleNamespace

from src.core.config import OrchestrConfig, StorageConfig

import test_execution_worker_cli as execution_cli


def test_resource_lease_namespace_is_explicit_and_validated():
    config = OrchestrConfig(resource_lease_namespace="qa:test:lease:abcd")
    assert config.resource_lease_namespace == "qa:test:lease:abcd"
    with pytest.raises(ValueError, match="resource_lease_namespace"):
        OrchestrConfig(resource_lease_namespace="qa test")


@pytest.mark.asyncio
@pytest.mark.parametrize("configured_url", [None, "", "   "])
async def test_missing_redis_is_reported_before_runtime_allocation(tmp_path, monkeypatch, configured_url):
    if configured_url is None:
        monkeypatch.delenv("QA_ISOLATED_RUNTIME_REDIS_URL", raising=False)
    else:
        monkeypatch.setenv("QA_ISOLATED_RUNTIME_REDIS_URL", configured_url)

    def unexpected_settings_read():
        raise AssertionError("runtime allocation started before Redis configuration was checked")

    monkeypatch.setattr(execution_cli, "get_settings", unexpected_settings_read)
    with pytest.raises(pytest.fail.Exception, match="QA_ISOLATED_RUNTIME_REDIS_URL"):
        async with execution_cli.isolated_runtime(tmp_path):
            pytest.fail("unconfigured runtime was yielded")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("override", [None, "127.0.0.1:19000"])
def test_live_rustfs_uses_project_configuration_unless_explicitly_overridden(monkeypatch, override):
    for key in ("QA_LIVE_RUSTFS_ENDPOINT", "QA_LIVE_RUSTFS_ACCESS_KEY", "QA_LIVE_RUSTFS_SECRET_KEY"):
        monkeypatch.delenv(key, raising=False)
    settings = SimpleNamespace(storage=StorageConfig(rustfs_endpoint="127.0.0.1:9000",
        rustfs_access_key="fixture-access", rustfs_secret_key="fixture-secret"))
    if override is not None:
        monkeypatch.setenv("QA_LIVE_RUSTFS_ENDPOINT", override)
        monkeypatch.setenv("QA_LIVE_RUSTFS_ACCESS_KEY", "override-access")
        monkeypatch.setenv("QA_LIVE_RUSTFS_SECRET_KEY", "override-secret")
    execution_cli.configure_live_rustfs(settings)
    assert settings.storage.rustfs_endpoint == (override or "127.0.0.1:9000")
    assert settings.storage.rustfs_access_key == ("override-access" if override else "fixture-access")
    assert settings.storage.rustfs_secret_key == ("override-secret" if override else "fixture-secret")
