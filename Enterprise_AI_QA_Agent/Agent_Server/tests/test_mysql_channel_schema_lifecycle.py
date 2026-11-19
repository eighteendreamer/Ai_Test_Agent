"""Prepared channel configuration keeps maintenance outside runtime startup."""
from __future__ import annotations

import hashlib
import json
import logging

from cryptography.fernet import Fernet
import pytest

from src.core.config import DatabaseConfig
from src.core.log_format import ContextFormatter
from src.infrastructure.channel_config_store import MySQLChannelConfigStore
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from src.schemas.channel_config import ChannelConfigCreateRequest, ChannelConfigUpdateRequest
from tests.test_mysql_model_schema_lifecycle import live, model_login


def physical_channels(settings):
    table=settings.database.channel_config_table
    with mysql_raw_connection(settings) as conn,conn.cursor() as cur:
        cur.execute("SELECT 1 FROM information_schema.tables WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=%s",(table,))
        if cur.fetchone() is None:
            return None
        cur.execute(f"SHOW CREATE TABLE `{table}`")
        ddl=dict(cur.fetchone())
        cur.execute(f"SELECT * FROM `{table}` ORDER BY id")
        rows=[dict(row) for row in cur.fetchall()]
    return ddl,hashlib.sha256(json.dumps(rows,default=str,sort_keys=True).encode()).hexdigest()


@pytest.fixture
def channel_login(model_login):
    p=model_login
    p.admin.database.channel_config_table=p.settings.database.channel_config_table="original_channels"
    key=Fernet.generate_key().decode("ascii")
    p.admin.database.channel_credential_encryption_key=p.settings.database.channel_credential_encryption_key=key
    # Reach the original store under real DML rights before the new config
    # Literal is implemented; the separate wire test still validates it.
    p.settings.database=p.settings.database.model_copy(update={
        "mysql_preinitialized_components":["channel_configs"]})
    p.original_channels,p.channels=MySQLChannelConfigStore(p.admin),MySQLChannelConfigStore(p.settings)
    p.original_channels.initialize()
    p.records=[p.original_channels.create(ChannelConfigCreateRequest(config_name="owned-"+domain,provider="feishu",
        domain=domain,enabled=domain=="lark",public_config={"app_id":"fixture-app"},
        credentials={"app_secret":"fixture-value"},description="原固定渠道配置")) for domain in ("feishu","lark")]
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        user,database=p.settings.database.mysql_user,p.admin.database.mysql_database
        cur.execute(f"REVOKE ALL PRIVILEGES ON `{database}`.`original_models` FROM %s@'%%'",(user,))
        cur.execute(f"GRANT SELECT,INSERT,UPDATE,DELETE ON `{database}`.`original_channels` TO %s@'%%'",(user,))
    with mysql_raw_connection(p.settings) as conn,conn.cursor() as cur:
        cur.execute("SHOW GRANTS")
        grants=[next(iter(row.values())) for row in cur.fetchall()]
        assert len(grants)==2
        assert any(row.startswith(f"GRANT SELECT, INSERT, UPDATE, DELETE ON `{database}`.`original_channels` TO ") for row in grants)
    return p


@live
def test_prepared_channels_preserve_original_ciphertext_and_support_original_crud(channel_login,caplog):
    p=channel_login
    before=physical_channels(p.admin)
    with caplog.at_level(logging.INFO):
        p.channels.initialize()
        p.channels.initialize()
    assert physical_channels(p.admin)==before
    assert p.channels.list_all()==p.original_channels.list_all()==p.records
    for record in p.records:
        assert p.channels.credentials_for(record)=={"app_secret":"fixture-value"}
        public=p.channels.to_public(record)
        assert public.status==("configured" if record.enabled else "disabled") and public.has_credentials
        assert "credential_ciphertext" not in public.model_dump() and "fixture-value" not in public.model_dump_json()
    events=[r for r in caplog.records if r.message=="mysql_component_initialized"]
    assert len(events)==2
    for record in events:
        assert json.loads(ContextFormatter("%(message)s").format(record).split(" diagnostics=",1)[1])=={
            "schema_component":"channel_configs","schema_mode":"preinitialized"}
    original=p.records[0]
    updated=p.channels.update(original.id,ChannelConfigUpdateRequest(config_name="edited",provider=original.provider,
        domain=original.domain,enabled=True,public_config=original.public_config,description="原更新入口"))
    assert updated.credential_ciphertext==original.credential_ciphertext and updated.enabled
    changed=physical_channels(p.admin)
    with pytest.raises(ValueError,match="already exists"):
        p.channels.create(ChannelConfigCreateRequest(config_name="duplicate",provider="feishu",domain="lark"))
    # A rejected INSERT can consume MySQL's next AUTO_INCREMENT value.  Its
    # original business rows must remain intact; readiness itself is compared
    # against the complete DDL and row digest before and after every initialize.
    assert physical_channels(p.admin)[1]==changed[1]
    assert p.channels.list_all()==[updated,p.records[1]]
    created=p.channels.create(ChannelConfigCreateRequest(config_name="new-qq",provider="qq",domain="qq",
        public_config={"app_id":"fixture-qq"}))
    assert created.id>max(record.id for record in p.records)
    assert p.channels.delete(created.id)==created
    changed=physical_channels(p.admin)
    p.channels.initialize()
    assert physical_channels(p.admin)==changed


@live
@pytest.mark.parametrize("damage,reason",[("table","relation_missing"),("column","columns_missing"),
    ("unique","unique_key_missing"),("prefix","unique_key_missing"),("id_unique","unique_key_missing"),
    ("auto_increment","auto_increment_missing")])
def test_prepared_channels_reject_missing_structure_without_repair(channel_login,damage,reason):
    p=channel_login
    statements={"table":"DROP TABLE original_channels",
        "column":"ALTER TABLE original_channels DROP COLUMN description",
        "unique":"ALTER TABLE original_channels DROP INDEX uniq_channel_provider_domain",
        "prefix":"ALTER TABLE original_channels DROP INDEX uniq_channel_provider_domain, "
            "ADD UNIQUE KEY uniq_channel_provider_domain (provider(8),domain(8))",
        "id_unique":"ALTER TABLE original_channels DROP PRIMARY KEY, ADD KEY ordinary_id (id)",
        "auto_increment":"ALTER TABLE original_channels MODIFY id BIGINT NOT NULL"}
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute(statements[damage])
    before=physical_channels(p.admin)
    with pytest.raises(ValueError,match=reason):
        p.channels.initialize()
    assert physical_channels(p.admin)==before


@live
def test_prepared_channels_accept_equivalent_key_and_require_legacy_column_maintenance(channel_login):
    p=channel_login
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("ALTER TABLE original_channels DROP INDEX uniq_channel_provider_domain, "
            "ADD UNIQUE KEY equivalent_channel_identity (domain,provider)")
    before=physical_channels(p.admin)
    p.channels.initialize()
    assert physical_channels(p.admin)==before
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("ALTER TABLE original_channels DROP COLUMN credential_version")
    damaged=physical_channels(p.admin)
    with pytest.raises(ValueError,match="columns_missing"):
        p.channels.initialize()
    assert physical_channels(p.admin)==damaged
    p.original_channels.initialize()
    repaired=physical_channels(p.admin)
    p.channels.initialize()
    assert physical_channels(p.admin)==repaired
    assert [(r.id,r.provider,r.domain,r.credential_ciphertext) for r in p.channels.list_all()]==[
        (r.id,r.provider,r.domain,r.credential_ciphertext) for r in p.records]


@live
def test_prepared_channel_catalog_may_be_empty_without_creating_defaults(channel_login):
    p=channel_login
    for record in p.records:
        p.original_channels.delete(record.id)
    before=physical_channels(p.admin)
    p.channels.initialize()
    assert p.channels.list_all()==[] and physical_channels(p.admin)==before


def test_channel_component_round_trips_in_original_database_config(monkeypatch):
    config=DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        mysql_preinitialized_components=["model_configs","application_configs","channel_configs"])
    assert config.mysql_preinitialized_components==["model_configs","application_configs","channel_configs"]
    from src.core.config import Settings
    monkeypatch.setenv("DATABASE__MYSQL_PREINITIALIZED_COMPONENTS",'["channel_configs"]')
    assert Settings().database.mysql_preinitialized_components==["channel_configs"]
