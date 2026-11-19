"""Actual MySQL DML login cannot perform model maintenance during startup."""
from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.exc import DBAPIError

from src.core.config import DatabaseConfig, get_settings
from src.core.log_format import ContextFormatter
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.sqlalchemy_runtime import mysql_engine, mysql_raw_connection
from src.schemas.settings import ModelConfigUpdateRequest


live = pytest.mark.skipif(os.getenv("RUN_LIVE_MYSQL_TESTS") != "1",
    reason="requires existing authorized MySQL; only creates owned UUID database and login")


def physical_models(settings):
    table = settings.database.llm_model_table
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT TABLE_NAME FROM information_schema.tables WHERE table_schema=DATABASE() AND table_name=%s", (table,))
        if cur.fetchone() is None:
            return None
        cur.execute(f"SHOW CREATE TABLE `{table}`")
        ddl = dict(cur.fetchone())
        cur.execute(f"SELECT * FROM `{table}` ORDER BY id")
        rows = [dict(row) for row in cur.fetchall()]
    return ddl, hashlib.sha256(json.dumps(rows, default=str, sort_keys=True).encode()).hexdigest()


@pytest.fixture
def model_login(tmp_path):
    base = get_settings().model_copy(deep=True)
    database, user = "up_model_schema_" + uuid4().hex[:16], "up_model_" + uuid4().hex[:16]
    admin = base.model_copy(deep=True)
    admin.database.mysql_database = database
    admin.database.llm_model_table = "original_models"
    runtime = admin.model_copy(deep=True)
    # model_copy permits declaring the new contract before its config field
    # exists, so the red baseline reaches the real original CREATE denial.
    runtime.database = runtime.database.model_copy(update={"mysql_preinitialized_components": ["model_configs"]})
    runtime.database.mysql_user, runtime.database.mysql_password = user, secrets.token_hex(24)
    original, store = MySQLModelConfigStore(admin), MySQLModelConfigStore(runtime)
    database_created = user_created = False
    try:
        with mysql_raw_connection(base) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s", (database,))
            assert cur.fetchone() is None
            cur.execute(f"CREATE DATABASE `{database}` CHARACTER SET utf8mb4")
            database_created = True
            cur.execute("SELECT 1 FROM mysql.user WHERE User=%s", (user,))
            assert cur.fetchone() is None
            try:
                cur.execute("CREATE USER %s@'%%' IDENTIFIED BY %s", (user, runtime.database.mysql_password))
            except Exception as exc:
                raise RuntimeError(f"Cannot create owned MySQL runtime login ({type(exc).__name__})") from None
            user_created = True
        original.initialize()
        payload = ModelConfigUpdateRequest(model_name="original-profile", provider="openai",
            base_url="http://127.0.0.1:1/v1", api_key="", is_active=True, max_output_tokens=2048,
            request_profile={"revision": 1, "output_formats": ["json_object"], "chat_token_parameter": "max_tokens"})
        original.upsert(payload)
        with mysql_raw_connection(base) as conn, conn.cursor() as cur:
            cur.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON `{database}`.`original_models` TO %s@'%%'", (user,))
        with mysql_raw_connection(runtime) as conn, conn.cursor() as cur:
            cur.execute("SHOW GRANTS")
            grants = [next(iter(row.values())) for row in cur.fetchall()]
            assert len(grants) == 2
            assert any(row.startswith("GRANT USAGE ON *.* TO ") for row in grants)
            assert any(row.startswith(f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{database}`.`original_models` TO ") for row in grants)
        yield SimpleNamespace(admin=admin, settings=runtime, original=original, store=store, payload=payload)
    finally:
        mysql_engine(runtime).dispose()
        mysql_engine(admin).dispose()
        deadline = time.monotonic() + 5
        with mysql_raw_connection(base) as conn, conn.cursor() as cur:
            if user_created:
                while True:
                    cur.execute("SELECT COUNT(*) AS count FROM information_schema.PROCESSLIST WHERE USER=%s", (user,))
                    if cur.fetchone()["count"] == 0:
                        break
                    assert time.monotonic() < deadline, "Owned MySQL runtime connections did not close"
                    time.sleep(.05)
                cur.execute("SELECT Host FROM mysql.user WHERE User=%s", (user,))
                assert [row["Host"] for row in cur.fetchall()] == ["%"]
                cur.execute("DROP USER %s@'%%'", (user,))
                cur.execute("SELECT 1 FROM mysql.user WHERE User=%s", (user,))
                assert cur.fetchone() is None
            if database_created:
                cur.execute("SELECT COUNT(*) AS count FROM information_schema.PROCESSLIST WHERE DB=%s", (database,))
                assert cur.fetchone()["count"] == 0
                cur.execute(f"DROP DATABASE `{database}`")
                cur.execute("SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s", (database,))
                assert cur.fetchone() is None
        (tmp_path / "mysql-owned-cleanup.json").write_text(json.dumps({
            "database_removed": database_created, "runtime_login_removed": user_created}), encoding="utf-8")


@live
def test_dml_login_initializes_without_rewriting_original_model_and_can_edit(model_login, caplog):
    p = model_login
    before, original = physical_models(p.admin), p.original.list_all()
    with caplog.at_level(logging.INFO):
        p.store.initialize()
        p.store.initialize()
    assert physical_models(p.admin) == before
    assert p.store.list_all() == original
    assert p.store.get_for_application("task_execution") == p.original.get_default_active()
    records = [r for r in caplog.records if r.message == "mysql_component_initialized"]
    assert len(records) == 2
    for record in records:
        assert json.loads(ContextFormatter("%(message)s").format(record).split(" diagnostics=", 1)[1]) == {
            "schema_component": "model_configs", "schema_mode": "preinitialized"}
    changed = p.payload.model_copy(update={"max_output_tokens": 3072,
        "request_profile": p.payload.request_profile.model_copy(update={"revision": 2})})
    p.store.update_existing("original-profile", changed)
    assert p.store.get_by_name("original-profile").request_profile.revision == 2
    assert p.store.get_default_active().max_output_tokens == 3072
    changed_before = physical_models(p.admin)
    p.store.initialize()
    assert physical_models(p.admin) == changed_before
    # Test the real server grants, rather than replacing or filtering SQL.
    with mysql_raw_connection(p.settings) as conn, conn.cursor() as cur:
        with pytest.raises(DBAPIError) as error:
            cur.execute("CREATE TABLE forbidden_runtime_ddl (id INT)")
        assert error.value.orig.args[0] == 1142


@live
@pytest.mark.parametrize("damage,reason", [("table", "relation_missing"), ("column", "columns_missing"),
    ("unique", "unique_key_missing"), ("prefix", "unique_key_missing"), ("auto_increment", "auto_increment_missing")])
def test_runtime_refuses_unready_model_schema_without_repair(model_login, damage, reason):
    p = model_login
    statements = {
        "table": "DROP TABLE original_models",
        "column": "ALTER TABLE original_models DROP COLUMN request_profile",
        "unique": "ALTER TABLE original_models DROP INDEX model_name",
        "prefix": "ALTER TABLE original_models DROP INDEX model_name, ADD UNIQUE KEY prefix_name (model_name(32))",
        "auto_increment": "ALTER TABLE original_models MODIFY id BIGINT NOT NULL",
    }
    with mysql_raw_connection(p.admin) as conn, conn.cursor() as cur:
        cur.execute(statements[damage])
    before = physical_models(p.admin)
    with pytest.raises(ValueError, match=reason):
        p.store.initialize()
    assert physical_models(p.admin) == before


@live
@pytest.mark.parametrize("pending", ["empty", "applications_null", "applications_empty", "applications_multiple", "active", "transport"])
def test_runtime_reports_original_pending_model_migrations_without_applying_them(model_login, pending):
    p = model_login
    updates = {"empty": "DELETE FROM original_models",
        "applications_null": "UPDATE original_models SET applications=NULL WHERE model_name='original-profile'",
        "applications_empty": "UPDATE original_models SET applications=JSON_ARRAY() WHERE model_name='original-profile'",
        "applications_multiple": "UPDATE original_models SET applications=JSON_ARRAY('task_execution','embedding_retrieval') WHERE model_name='original-profile'",
        "active": "UPDATE original_models SET active_application=NULL WHERE model_name='original-profile'",
        "transport": "UPDATE original_models SET transport=' ' WHERE model_name='original-profile'"}
    with mysql_raw_connection(p.admin) as conn, conn.cursor() as cur:
        cur.execute(updates[pending])
        conn.commit()
    before = physical_models(p.admin)
    reason = "defaults_missing" if pending == "empty" else "data_migration_required"
    with pytest.raises(ValueError, match=reason):
        p.store.initialize()
    assert physical_models(p.admin) == before
    p.original.initialize()
    repaired = physical_models(p.admin)
    p.store.initialize()
    assert physical_models(p.admin) == repaired


@live
def test_mysql_verification_is_server_read_only_even_with_dml_privileges(model_login):
    from src.infrastructure.mysql_schema_lifecycle import MySQLSchemaRelation, initialize_mysql_component

    p = model_login
    before = physical_models(p.admin)
    with pytest.raises(DBAPIError) as error:
        initialize_mysql_component(p.settings, "model_configs", (MySQLSchemaRelation("original_models", ("id",)),),
            lambda: pytest.fail("Runtime cannot call maintenance"),
            verify=lambda cur: cur.execute("UPDATE original_models SET max_output_tokens=1"))
    assert error.value.orig.args[0] == 1792
    assert physical_models(p.admin) == before
    p.store.initialize()
    assert physical_models(p.admin) == before


@live
def test_mysql_runtime_metadata_wait_is_bounded_and_pool_timeout_restored(model_login):
    p = model_login
    p.settings.database.mysql_schema_check_timeout_seconds = 1
    before = physical_models(p.admin)
    with mysql_raw_connection(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT CONNECTION_ID() AS id,@@session.lock_wait_timeout AS timeout")
        original_session = dict(cur.fetchone())
    with mysql_raw_connection(p.admin) as conn, conn.cursor() as cur:
        cur.execute("LOCK TABLES original_models WRITE")
        try:
            started = time.monotonic()
            with pytest.raises(DBAPIError) as error:
                p.store.initialize()
            assert error.value.orig.args[0] == 1205
            assert .8 <= time.monotonic() - started < 5
        finally:
            cur.execute("UNLOCK TABLES")
    with mysql_raw_connection(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT CONNECTION_ID() AS id,@@session.lock_wait_timeout AS timeout")
        assert dict(cur.fetchone()) == original_session
    p.store.initialize()
    assert physical_models(p.admin) == before


def test_mysql_runtime_configuration_defaults_and_explicit_mode(monkeypatch):
    automatic = DatabaseConfig(redis_url="redis://127.0.0.1:1/0")
    assert automatic.mysql_preinitialized_components == []
    configured = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", mysql_preinitialized_components=["model_configs"])
    assert configured.model_dump()["mysql_preinitialized_components"] == ["model_configs"]
    assert configured.mysql_schema_check_timeout_seconds > 0
    # Exercise the same nested environment contract used by original child CLI.
    from src.core.config import Settings
    monkeypatch.setenv("DATABASE__MYSQL_PREINITIALIZED_COMPONENTS", '["model_configs"]')
    monkeypatch.setenv("DATABASE__MYSQL_SCHEMA_CHECK_TIMEOUT_SECONDS", '2')
    settings = Settings()
    assert settings.database.mysql_preinitialized_components == ["model_configs"]
    assert settings.database.mysql_schema_check_timeout_seconds == 2
    with pytest.raises(ValidationError):
        DatabaseConfig(redis_url="redis://127.0.0.1:1/0", mysql_preinitialized_components=["unknown_store"])
    with pytest.raises(ValidationError):
        DatabaseConfig(redis_url="redis://127.0.0.1:1/0", mysql_schema_check_timeout_seconds=0)
