"""Nonempty acceptance must retain DDL while observing the real insert counter."""
from __future__ import annotations

import json

import pytest

from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from src.infrastructure.channel_config_store import MySQLChannelConfigStore
from tests.test_mysql_model_schema_lifecycle import live, model_login
from tests.test_preinitialized_full_runtime import assert_mysql_runtime_originals, mysql_relation_facts

pytestmark = live


def test_first_empty_table_observation_reads_live_counter_and_restores_session_setting(model_login, tmp_path):
    p = model_login
    p.admin.database.channel_config_table = "original_empty_channels"
    MySQLChannelConfigStore(p.admin).initialize()
    with mysql_raw_connection(p.admin) as conn, conn.cursor() as cur:
        cur.execute("SELECT @@session.information_schema_stats_expiry AS value")
        original = cur.fetchone()["value"]
        first = mysql_relation_facts(cur, p.admin, p.admin.database.channel_config_table)
        second = mysql_relation_facts(cur, p.admin, p.admin.database.channel_config_table)
        cur.execute("SELECT @@session.information_schema_stats_expiry AS value")
        assert cur.fetchone()["value"] == original
    (tmp_path / "empty-channel-original-observations.json").write_text(
        json.dumps({"first": first, "second": second}, indent=2), encoding="utf-8")
    assert first == second
    assert first["auto_increment"] == 1


def observe(settings):
    table = settings.database.llm_model_table
    with mysql_raw_connection(settings) as connection, connection.cursor() as cursor:
        return {table: mysql_relation_facts(cursor, settings, table)}


def insert_reviewed_model(p):
    return p.store.upsert(p.payload.model_copy(update={"model_name": "controlled-sdk-main", "is_active": True}))


def test_original_model_insert_preserves_structure_while_advancing_counter(model_login, tmp_path):
    p = model_login
    before = observe(p.admin)
    insert_reviewed_model(p)
    after = observe(p.admin)
    (tmp_path / "mysql-insert-observations.json").write_text(
        json.dumps({"before": before, "after": after}, indent=2), encoding="utf-8")
    table = p.settings.database.llm_model_table
    assert after[table]["auto_increment"] == before[table]["auto_increment"] + 1
    assert after[table]["identity"] == before[table]["identity"]
    assert_mysql_runtime_originals(before, after, table)


@pytest.mark.parametrize("damage", ["column", "index", "auto_increment"])
def test_model_insert_never_hides_actual_schema_drift(model_login, damage):
    p = model_login
    before = observe(p.admin)
    insert_reviewed_model(p)
    statements = {
        "column": "ALTER TABLE original_models ADD COLUMN unexpected_column INT NULL",
        "index": "ALTER TABLE original_models ADD KEY unexpected_index (model_name)",
        "auto_increment": "ALTER TABLE original_models MODIFY id BIGINT NOT NULL",
    }
    with mysql_raw_connection(p.admin) as connection, connection.cursor() as cursor:
        cursor.execute(statements[damage])
    with pytest.raises(AssertionError):
        assert_mysql_runtime_originals(before, observe(p.admin), p.settings.database.llm_model_table)
