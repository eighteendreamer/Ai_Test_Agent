"""A read-only sponsor login cannot seed or repair startup state."""
from __future__ import annotations

import hashlib
import json
import logging

from fastapi import FastAPI
import httpx
import pytest

from src.api.routes.sponsors import router
from src.core.config import DatabaseConfig, Settings
from src.core.log_format import ContextFormatter
from src.infrastructure.sponsor_config_store import MySQLSponsorConfigStore
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from tests.test_mysql_model_schema_lifecycle import live, model_login


def physical_sponsors(settings):
    table=settings.database.sponsor_config_table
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
def sponsor_login(model_login):
    p=model_login
    p.admin.database.sponsor_config_table=p.settings.database.sponsor_config_table="original_sponsors"
    p.settings.database=p.settings.database.model_copy(update={"mysql_preinitialized_components":["sponsor_configs"]})
    p.original_sponsors,p.sponsors=MySQLSponsorConfigStore(p.admin),MySQLSponsorConfigStore(p.settings)
    p.original_sponsors.initialize()
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("UPDATE original_sponsors SET logo_file='custom-logo.svg',sort_order=8,description='原定制配置'")
        cur.execute("INSERT INTO original_sponsors (name,logo_file,website_url,sort_order,enabled) "
            "VALUES ('owned-disabled','disabled.svg','http://127.0.0.1:1',0,0)")
        conn.commit()
        user,database=p.settings.database.mysql_user,p.admin.database.mysql_database
        cur.execute(f"REVOKE ALL PRIVILEGES ON `{database}`.`original_models` FROM %s@'%%'",(user,))
        cur.execute(f"GRANT SELECT ON `{database}`.`original_sponsors` TO %s@'%%'",(user,))
    with mysql_raw_connection(p.settings) as conn,conn.cursor() as cur:
        cur.execute("SHOW GRANTS")
        grants=[next(iter(row.values())) for row in cur.fetchall()]
        assert len(grants)==2 and any(row.startswith(
            f"GRANT SELECT ON `{database}`.`original_sponsors` TO ") for row in grants)
    return p


@live
@pytest.mark.asyncio
async def test_read_only_sponsor_runtime_preserves_custom_rows_and_original_http(sponsor_login,caplog):
    p=sponsor_login
    before=physical_sponsors(p.admin)
    original=p.original_sponsors.list_enabled()
    with caplog.at_level(logging.INFO):
        p.sponsors.initialize()
        p.sponsors.initialize()
    assert physical_sponsors(p.admin)==before
    assert p.sponsors.list_enabled()==original and len(original)==1
    assert original[0].logo_url=="/sponsors/custom-logo.svg"
    app=FastAPI()
    app.state.sponsor_config_store=p.sponsors
    app.include_router(router,prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="http://owned-api") as client:
        response=await client.get("/api/v1/sponsors")
        assert response.status_code==200 and response.json()==[r.model_dump(mode="json") for r in original]
    assert physical_sponsors(p.admin)==before
    events=[r for r in caplog.records if r.message=="mysql_component_initialized"]
    assert len(events)==2
    for record in events:
        assert json.loads(ContextFormatter("%(message)s").format(record).split(" diagnostics=",1)[1])=={
            "schema_component":"sponsor_configs","schema_mode":"preinitialized"}


@live
@pytest.mark.parametrize("damage,reason",[("table","relation_missing"),("column","columns_missing"),
    ("name_unique","unique_key_missing"),("id_unique","unique_key_missing"),
    ("prefix","unique_key_missing"),("auto_increment","auto_increment_missing")])
def test_read_only_sponsor_runtime_rejects_missing_structure_without_repair(sponsor_login,damage,reason):
    p=sponsor_login
    statements={"table":"DROP TABLE original_sponsors",
        "column":"ALTER TABLE original_sponsors DROP COLUMN description",
        "name_unique":"ALTER TABLE original_sponsors DROP INDEX uniq_sponsor_name",
        "id_unique":"ALTER TABLE original_sponsors DROP PRIMARY KEY, ADD KEY ordinary_id (id)",
        "prefix":"ALTER TABLE original_sponsors DROP INDEX uniq_sponsor_name, "
            "ADD UNIQUE KEY uniq_sponsor_name (name(8))",
        "auto_increment":"ALTER TABLE original_sponsors MODIFY id BIGINT NOT NULL"}
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute(statements[damage])
    before=physical_sponsors(p.admin)
    with pytest.raises(ValueError,match=reason):
        p.sponsors.initialize()
    assert physical_sponsors(p.admin)==before


@live
def test_sponsor_defaults_require_maintenance_but_all_disabled_rows_are_preserved(sponsor_login):
    p=sponsor_login
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("UPDATE original_sponsors SET enabled=0")
        conn.commit()
    before=physical_sponsors(p.admin)
    p.sponsors.initialize()
    assert p.sponsors.list_enabled()==[] and physical_sponsors(p.admin)==before
    with mysql_raw_connection(p.admin) as conn,conn.cursor() as cur:
        cur.execute("DELETE FROM original_sponsors")
        conn.commit()
    empty=physical_sponsors(p.admin)
    with pytest.raises(ValueError,match="defaults_missing"):
        p.sponsors.initialize()
    assert physical_sponsors(p.admin)==empty
    p.original_sponsors.initialize()
    seeded=physical_sponsors(p.admin)
    p.sponsors.initialize()
    assert physical_sponsors(p.admin)==seeded and p.sponsors.list_enabled()==p.original_sponsors.list_enabled()


def test_sponsor_component_uses_original_database_and_environment_contract(monkeypatch):
    config=DatabaseConfig(redis_url="redis://127.0.0.1:1/0",mysql_preinitialized_components=["sponsor_configs"])
    assert config.mysql_preinitialized_components==["sponsor_configs"]
    monkeypatch.setenv("DATABASE__MYSQL_PREINITIALIZED_COMPONENTS",'["sponsor_configs"]')
    assert Settings().database.mysql_preinitialized_components==["sponsor_configs"]
