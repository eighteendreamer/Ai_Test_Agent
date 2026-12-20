from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values

from src.core.config import Settings


EXAMPLE = Path(__file__).resolve().parents[1] / ".env.example"


def test_environment_example_loads_without_machine_settings(monkeypatch):
    for key in tuple(os.environ):
        if key.lower().split("__", 1)[0] in Settings.model_fields:
            monkeypatch.delenv(key)

    settings = Settings(_env_file=EXAMPLE)
    assert settings.database.mysql_port == 3306
    assert settings.database.redis_url == "redis://127.0.0.1:6379/0"
    assert "http://127.0.0.1:5175" in settings.frontend.cors_origins
    assert settings.docker.docker_managed_container_prefix == "qa-agent"
    assert settings.mail.agently_auth_lock_ttl_seconds == 600
    assert not settings.deep_agents.enabled


def test_environment_example_uses_the_declared_settings_groups():
    for key in dotenv_values(EXAMPLE):
        if key.startswith(("RUN_LIVE_", "QA_METRICS_")):
            continue
        group, _, field = key.lower().partition("__")
        assert group in Settings.model_fields, key
        if field:
            assert field in Settings.model_fields[group].annotation.model_fields, key
