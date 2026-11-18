"""The real main probe lost schema component and mode in rendered logs."""
from __future__ import annotations

import json
import logging

import pytest

from src.core.config import DatabaseConfig
from src.core.log_format import ContextFormatter
from src.infrastructure.postgres_schema_lifecycle import initialize_postgres_component


def test_schema_lifecycle_diagnostics_survive_original_production_formatter(caplog):
    from types import SimpleNamespace

    settings = SimpleNamespace(database=DatabaseConfig(redis_url="redis://127.0.0.1:1/0"))
    calls = []
    with caplog.at_level(logging.INFO, logger="src.infrastructure.postgres_schema_lifecycle"):
        initialize_postgres_component(settings, "resource_quotas", (), lambda: calls.append("initialize"))
    assert calls == ["initialize"]
    records = [r for r in caplog.records if r.message in (
        "postgres_component_initialization_started", "postgres_component_initialized")]
    assert len(records) == 2
    for record in records:
        rendered = ContextFormatter("%(message)s").format(record)
        assert " diagnostics=" in rendered
        assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {
            "schema_component": "resource_quotas", "schema_mode": "automatic"}


@pytest.mark.parametrize("value,expected", [(None, None), ({"private": "do not render"}, "<unsupported>")])
def test_schema_diagnostics_keep_private_extras_and_non_scalars_hidden(value, expected):
    record = logging.makeLogRecord({"msg": "postgres_preinitialized_relation_unavailable",
        "schema_component": value, "schema_mode": "preinitialized", "schema_relation": "public.agent_projects",
        "schema_reason": "unique_key_missing", "private_payload": "private payload must remain absent"})
    rendered = ContextFormatter("%(message)s").format(record)
    assert " diagnostics=" in rendered
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {
        "schema_component": expected, "schema_mode": "preinitialized",
        "schema_relation": "public.agent_projects", "schema_reason": "unique_key_missing"}
    assert "private payload" not in rendered and "do not render" not in rendered
