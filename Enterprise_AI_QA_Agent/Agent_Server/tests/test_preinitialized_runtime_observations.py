"""Real database observations preserve typed facts across evidence JSON."""
from __future__ import annotations

import json

import pytest

from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_preinitialized_full_runtime import database_facts


@pytest.mark.asyncio
async def test_postgres_physical_observations_roundtrip_without_stringifying_columns(
        restricted_checkpoint_login, tmp_path):
    p = restricted_checkpoint_login
    facts = database_facts(p.h.settings, p.h.settings.deep_agents.checkpoint_schema)
    path = tmp_path / "postgres-physical-observations.json"
    path.write_text(json.dumps(facts, indent=2), encoding="utf-8")
    restored = json.loads(path.read_bytes())
    assert restored == facts
    assert restored
    columns = [column for relation in restored.values() for column in relation["columns"]]
    assert columns and all(isinstance(column, dict) for column in columns)
    assert all(type(column["attnotnull"]) is bool for column in columns)
    assert all(type(column["atttypid"]) is int for column in columns)
    assert database_facts(p.h.settings, p.h.settings.deep_agents.checkpoint_schema) == facts
