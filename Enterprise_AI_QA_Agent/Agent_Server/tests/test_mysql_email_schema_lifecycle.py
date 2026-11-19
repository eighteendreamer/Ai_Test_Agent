"""Email maintenance is verified without changing frozen mailbox state."""
from __future__ import annotations

import hashlib
import json
import logging

import pytest

from src.core.config import DatabaseConfig, Settings
from src.core.log_format import ContextFormatter
from src.infrastructure.email_config_store import MySQLEmailConfigStore
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from src.schemas.email_config import EmailConfigCreateRequest, EmailConfigUpdateRequest
from tests.test_mysql_model_schema_lifecycle import live, model_login


def physical_emails(settings):
    table=settings.database.email_config_table
    with mysql_raw_connection(settings) as conn,conn.cursor() as cur:
        cur.execute("SELECT 1 FROM information_schema.tables WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",(table,))
        if cur.fetchone() is None:
            return None
        cur.execute(f"SHOW CREATE TABLE `{table}`")
        ddl=dict(cur.fetchone())
        cur.execute(f"SELECT * FROM `{table}` ORDER BY 1")
        rows=[dict(row) for row in cur.fetchall()]
        cur.execute("SELECT TABLE_NAME FROM information_schema.tables WHERE TABLE_SCHEMA=DATABASE() "
            "AND TABLE_NAME LIKE %s",(table+"%",))
        names=sorted(row["TABLE_NAME"] for row in cur.fetchall())
    return ddl,hashlib.sha256(json.dumps(rows,default=str,sort_keys=True).encode()).hexdigest(),names


@pytest.fixture
def email_login(model_login):
    p=model_login
    p.admin.database.email_config_table=p.settings.database.email_config_table="original_emails"
    p.settings.database=p.settings.database.model_copy(update={"mysql_preinitialized_components":["email_configs"]})
    p.original_emails,p.emails=MySQLEmailConfigStore(p.admin),MySQLEmailConfigStore(p.settings)
    p.original_emails.initialize()
    p.records=[p.original_emails.create(EmailConfigCreateRequest(config_name="owned-"+provider,provider=provider,
        sender_email=provider+"@example.invalid",enabled=index==0,is_default=index==0,
        description="原邮箱配置",extra_config={"region":"fixture-region"}))
        for index,provider in enumerate(("agentmail","openmail"))]
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("INSERT INTO original_emails (config_name,provider,sender_email,enabled,is_default) "
            "VALUES ('old-disabled','smtp','retired@example.invalid',0,0)")
        conn.commit()
        user,database=p.settings.database.mysql_user,p.admin.database.mysql_database
        cur.execute(f"REVOKE ALL PRIVILEGES ON `{database}`.`original_models` FROM %s@'%%'",(user,))
        cur.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON `{database}`.`original_emails` TO %s@'%%'",(user,))
    return p


@live
def test_prepared_mailbox_state_and_original_crud_remain_available(email_login,caplog):
    p=email_login
    before=physical_emails(p.admin)
    with caplog.at_level(logging.INFO):
        p.emails.initialize()
        p.emails.initialize()
    assert physical_emails(p.admin)==before and p.emails.list_all()==p.records
    events=[r for r in caplog.records if r.message=="mysql_component_initialized"]
    assert len(events)==2
    for record in events:
        assert json.loads(ContextFormatter("%(message)s").format(record).split(" diagnostics=",1)[1])=={
            "schema_component":"email_configs","schema_mode":"preinitialized"}
    original=p.records[1]
    updated=p.emails.update(original.id,EmailConfigUpdateRequest(config_name="edited",provider=original.provider,
        sender_email=original.sender_email,extra_config=original.extra_config,description="原更新"))
    assert updated.extra_config==original.extra_config
    active=p.emails.activate(updated.id)
    changed=physical_emails(p.admin)
    p.emails.initialize()
    assert physical_emails(p.admin)==changed
    assert active.enabled and active.is_default and not p.emails.get_by_id(p.records[0].id).enabled
    assert p.emails.to_public(active).description=="原更新"
    assert p.emails.delete(active.id)==(active,None)


@live
def test_prepared_email_readiness_is_available_with_only_select(email_login):
    p=email_login
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        database,user=p.admin.database.mysql_database,p.settings.database.mysql_user
        cur.execute(f"REVOKE INSERT,UPDATE,DELETE ON `{database}`.`original_emails` FROM %s@'%%'",(user,))
    with mysql_raw_connection(p.settings) as conn,conn.cursor() as cur:
        cur.execute("SHOW GRANTS")
        grants=[next(iter(row.values())) for row in cur.fetchall()]
        assert len(grants)==2 and any(row.startswith(
            f"GRANT SELECT ON `{database}`.`original_emails` TO ") for row in grants)
    before=physical_emails(p.admin)
    p.emails.initialize()
    assert physical_emails(p.admin)==before and p.emails.list_all()==p.records


@live
@pytest.mark.parametrize("damage,reason",[("table","relation_missing"),("column","columns_missing"),
    ("name_unique","unique_key_missing"),("prefix","unique_key_missing"),("id_unique","unique_key_missing"),
    ("auto_increment","auto_increment_missing")])
def test_prepared_email_schema_requires_maintenance_without_attempting_repair(email_login,damage,reason):
    p=email_login
    statements={"table":"DROP TABLE original_emails",
        "column":"ALTER TABLE original_emails DROP COLUMN description",
        "name_unique":"ALTER TABLE original_emails DROP INDEX uniq_email_config_name",
        "prefix":"ALTER TABLE original_emails DROP INDEX uniq_email_config_name, "
            "ADD UNIQUE KEY uniq_email_config_name (config_name(8))",
        "id_unique":"ALTER TABLE original_emails DROP PRIMARY KEY, ADD KEY ordinary_id (id)",
        "auto_increment":"ALTER TABLE original_emails MODIFY id BIGINT NOT NULL"}
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute(statements[damage])
    before=physical_emails(p.admin)
    with pytest.raises(ValueError,match=reason):
        p.emails.initialize()
    assert physical_emails(p.admin)==before


@live
@pytest.mark.parametrize("change",[
    "UPDATE original_emails SET config_name='' WHERE provider='openmail'",
    "UPDATE original_emails SET owner_agent_key='old-agent' WHERE provider='agentmail'",
    "UPDATE original_emails SET owner_agent_key='GLOBAL' WHERE provider='agentmail'",
    "UPDATE original_emails SET enabled=1,is_default=1 WHERE provider='smtp'",
    "UPDATE original_emails SET enabled=1 WHERE provider='openmail'",
    "UPDATE original_emails SET is_default=0 WHERE provider='agentmail'",
    "UPDATE original_emails SET is_default=1 WHERE provider='openmail'",
])
def test_pending_original_data_normalization_is_read_only_and_maintenance_restores_it(email_login,change):
    p=email_login
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute(change)
        conn.commit()
    before=physical_emails(p.admin)
    with pytest.raises(ValueError,match="data_migration_required"):
        p.emails.initialize()
    assert physical_emails(p.admin)==before
    p.original_emails.initialize()
    repaired=physical_emails(p.admin)
    p.emails.initialize()
    assert physical_emails(p.admin)==repaired


@live
def test_legacy_layout_is_not_swapped_by_runtime_and_original_maintenance_keeps_backup(email_login):
    p=email_login
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("DROP TABLE original_emails")
        cur.execute("CREATE TABLE original_emails (provider VARCHAR(64) PRIMARY KEY,enabled TINYINT NOT NULL DEFAULT 0,"
            "is_default TINYINT NOT NULL DEFAULT 0,from_email VARCHAR(255),from_name VARCHAR(255),reply_to VARCHAR(255),"
            "config_json LONGTEXT,created_at DATETIME DEFAULT CURRENT_TIMESTAMP,updated_at DATETIME DEFAULT CURRENT_TIMESTAMP)")
        cur.execute("INSERT INTO original_emails (provider,enabled,is_default,from_email,config_json) "
            "VALUES ('agentmail',1,1,'fixture@example.invalid','{}')")
        conn.commit()
    before=physical_emails(p.admin)
    with pytest.raises(ValueError,match="columns_missing"):
        p.emails.initialize()
    assert physical_emails(p.admin)==before
    p.original_emails.initialize()
    migrated=physical_emails(p.admin)
    assert len(migrated[2])==2 and any("_legacy_" in name for name in migrated[2])
    p.emails.initialize()
    assert physical_emails(p.admin)==migrated and p.emails.list_all()[0].provider=="agentmail"


@live
def test_modern_layout_with_legacy_column_requires_original_migration(email_login):
    p=email_login
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("ALTER TABLE original_emails ADD COLUMN config_json LONGTEXT")
    before=physical_emails(p.admin)
    with pytest.raises(ValueError,match="legacy_layout_requires_migration"):
        p.emails.initialize()
    assert physical_emails(p.admin)==before


@live
def test_empty_and_disabled_default_without_active_mailbox_follow_original_rules(email_login):
    p=email_login
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("UPDATE original_emails SET enabled=0")
        conn.commit()
    before=physical_emails(p.admin)
    p.emails.initialize()
    assert physical_emails(p.admin)==before
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("DELETE FROM original_emails")
        conn.commit()
    empty=physical_emails(p.admin)
    p.emails.initialize()
    assert p.emails.list_all()==[] and physical_emails(p.admin)==empty


def test_email_component_round_trips_in_original_config_and_environment(monkeypatch):
    config=DatabaseConfig(redis_url="redis://127.0.0.1:1/0",mysql_preinitialized_components=["email_configs"])
    assert config.mysql_preinitialized_components==["email_configs"]
    monkeypatch.setenv("DATABASE__MYSQL_PREINITIALIZED_COMPONENTS",'["email_configs"]')
    assert Settings().database.mysql_preinitialized_components==["email_configs"]
