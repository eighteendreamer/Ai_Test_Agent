"""Original scoped settings and revisions work with a real table-only login."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from uuid import uuid4

import pytest

from src.application.settings.workspace_settings_service import WorkspaceSettingsService
from src.core.config import DatabaseConfig
from src.infrastructure.application_config_store import MySQLApplicationConfigStore
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from src.schemas.settings import GeneralSettingsPayload
from tests.test_mysql_model_schema_lifecycle import live, model_login


def physical_configs(settings):
    table = settings.database.application_config_table
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM information_schema.tables WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s", (table,))
        if cur.fetchone() is None:
            return None
        cur.execute(f"SHOW CREATE TABLE `{table}`")
        ddl = dict(cur.fetchone())
        cur.execute(f"SELECT * FROM `{table}` ORDER BY scope_key,config_key")
        rows = [dict(row) for row in cur.fetchall()]
    return ddl, hashlib.sha256(json.dumps(rows,default=str,sort_keys=True).encode()).hexdigest()


@pytest.fixture
def application_login(model_login, tmp_path):
    p = model_login
    p.admin.database.application_config_table = p.settings.database.application_config_table = "original_configs"
    p.settings.database.mysql_preinitialized_components += ["application_configs"]
    p.original_configs, p.configs = MySQLApplicationConfigStore(p.admin), MySQLApplicationConfigStore(p.settings)
    p.legacy = tmp_path / "legacy"
    p.legacy.mkdir()
    (p.legacy / "general_settings.json").write_text(json.dumps({"language":"ja-JP","reduceMotion":True}),encoding="utf-8")
    p.original_workspace = WorkspaceSettingsService(p.original_configs, p.legacy)
    p.original_workspace.initialize()
    p.original_workspace.update_general_settings(GeneralSettingsPayload(language="en-US",reduceMotion=True))
    (p.legacy / "general_settings.json").write_text("{",encoding="utf-8")
    p.workspace = WorkspaceSettingsService(p.configs,p.legacy)
    p.scopes = [uuid4().hex,uuid4().hex]
    for index,scope in enumerate(p.scopes):
        p.original_configs.save("target.fixture",{"value":index,"中文":[0,False,None]},scope_key=scope)
    with mysql_raw_connection(p.admin) as conn, conn.cursor() as cur:
        user, database = p.settings.database.mysql_user, p.admin.database.mysql_database
        cur.execute(f"REVOKE ALL PRIVILEGES ON `{database}`.`original_models` FROM %s@'%%'",(user,))
        cur.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON `{database}`.`original_configs` TO %s@'%%'",(user,))
    with mysql_raw_connection(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SHOW GRANTS")
        grants=[next(iter(row.values())) for row in cur.fetchall()]
        assert len(grants)==2
        assert any(row.startswith(f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{database}`.`original_configs` TO ") for row in grants)
    return p


@live
def test_application_readiness_preserves_settings_scopes_and_original_conditional_revision(application_login):
    p = application_login
    before = physical_configs(p.admin)
    p.workspace.initialize()
    p.configs.initialize()
    assert physical_configs(p.admin)==before
    assert p.workspace.get_general_settings()==p.original_workspace.get_general_settings()
    assert p.workspace.get_general_settings().language=="en-US"
    assert p.configs.get("workspace.general").revision==2
    assert p.workspace.get_channel_advanced_settings()==p.original_workspace.get_channel_advanced_settings()
    for scope in p.scopes:
        assert p.configs.get("target.fixture",scope_key=scope)==p.original_configs.get("target.fixture",scope_key=scope)
    assert p.configs.get("missing",scope_key=p.scopes[0]) is None
    stale = p.configs.save_if_revision("target.fixture",{"stale":True},scope_key=p.scopes[0],expected_revision=2)
    assert stale is None and physical_configs(p.admin)==before
    original = p.configs.get("target.fixture",scope_key=p.scopes[0])
    assert p.configs.save("target.fixture",{"stale":True},scope_key=p.scopes[0],only_if_missing=True)==original
    assert physical_configs(p.admin)==before
    updated = p.configs.save_if_revision("target.fixture",{"updated":False},scope_key=p.scopes[0],expected_revision=1)
    assert updated.revision==2 and updated.payload=={"updated":False}
    assert p.configs.get("target.fixture",scope_key=p.scopes[1]).revision==1
    changed=physical_configs(p.admin)
    p.workspace.initialize()
    assert physical_configs(p.admin)==changed


@live
def test_original_scoped_revision_compare_and_swap_has_only_one_real_winner(application_login):
    p = application_login
    scope = p.scopes[0]
    def save(value):
        return p.configs.save_if_revision("target.fixture",{"value":value},scope_key=scope,expected_revision=1)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results=list(pool.map(save,["one","two"]))
    winners=[result for result in results if result is not None]
    assert len(winners)==1 and winners[0].revision==2
    assert p.configs.get("target.fixture",scope_key=scope)==winners[0]
    assert p.configs.get("target.fixture",scope_key=p.scopes[1]).revision==1
    before=physical_configs(p.admin)
    p.configs.initialize()
    assert physical_configs(p.admin)==before


@live
@pytest.mark.parametrize("damage,reason",[("table","relation_missing"),("column","columns_missing"),
    ("unique","unique_key_missing"),("prefix","unique_key_missing")])
def test_application_schema_rejects_missing_or_prefix_identity_without_repair(application_login,damage,reason):
    p = application_login
    statements={"table":"DROP TABLE original_configs", "column":"ALTER TABLE original_configs DROP COLUMN revision",
        "unique":"ALTER TABLE original_configs DROP PRIMARY KEY",
        "prefix":"ALTER TABLE original_configs DROP PRIMARY KEY, ADD UNIQUE KEY prefix_identity (scope_key(16),config_key)"}
    with mysql_raw_connection(p.admin) as conn, conn.cursor() as cur:
        cur.execute(statements[damage])
    before=physical_configs(p.admin)
    with pytest.raises(ValueError,match=reason):
        p.configs.initialize()
    assert physical_configs(p.admin)==before


@live
def test_application_schema_accepts_equivalent_full_unique_key_and_keeps_invalid_payload_visible(application_login):
    p = application_login
    with mysql_raw_connection(p.admin) as conn, conn.cursor() as cur:
        cur.execute("ALTER TABLE original_configs DROP PRIMARY KEY, ADD UNIQUE KEY same_identity (config_key,scope_key)")
        cur.execute("UPDATE original_configs SET payload_json='[]' WHERE scope_key=%s",(p.scopes[0],))
        conn.commit()
    before=physical_configs(p.admin)
    p.configs.initialize()
    assert physical_configs(p.admin)==before
    with pytest.raises(ValueError,match="Invalid stored application configuration"):
        p.configs.get("target.fixture",scope_key=p.scopes[0])
    assert physical_configs(p.admin)==before


def test_mysql_application_component_round_trips_in_original_config():
    config=DatabaseConfig(redis_url="redis://127.0.0.1:1/0",mysql_preinitialized_components=["model_configs","application_configs"])
    assert config.model_dump()["mysql_preinitialized_components"]==["model_configs","application_configs"]
