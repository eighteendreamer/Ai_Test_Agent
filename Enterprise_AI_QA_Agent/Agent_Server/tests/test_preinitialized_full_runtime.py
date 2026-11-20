"""Exact restored main and Worker entries run with PG/MySQL DML rights."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from uuid import uuid4

from cryptography.fernet import Fernet
from psycopg import sql
import pytest
from redis.asyncio import Redis

from src.core.config import DeepAgentsConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.channel_config_store import MySQLChannelConfigStore
from src.infrastructure.email_config_store import MySQLEmailConfigStore
from src.infrastructure.mysql_schema_lifecycle import mysql_identifier
from src.infrastructure.sqlalchemy_runtime import mysql_engine, mysql_raw_connection, postgres_engine
from tests.test_ai_stream_main_composition_live import committed_sdk_release
from tests.test_execution_worker_cli import child_environment, configure_live_rustfs, isolated_runtime
from src.schemas.channel_config import ChannelConfigCreateRequest
from src.schemas.email_config import EmailConfigCreateRequest


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires original isolated PG/MySQL/RustFS and explicit Redis; no provider calls")
COMPONENTS = ["resource_quotas", "projects", "business_environments", "sessions", "api_credential_references",
    "task_outbox", "agent_tasks", "framework_model_calls", "resource_allocations", "browser_allocations",
    "compaction_records", "vector_rebuild_jobs", "embedding_jobs", "session_resources", "api_documents",
    "mcp_servers", "memory", "security_bugs", "test_cases", "case_imports", "case_vectors", "case_plans",
    "planning_tasks", "document_parse", "document_diff", "document_impact", "requirements",
    "business_applicability", "document_case_gen", "test_suites", "test_runs", "tool_jobs", "case_operations",
    "case_effect_evidence", "case_consumption", "smoke_catalog", "recordings", "recording_replay", "recording_scenes",
    "performance_metrics"]
PORTS = Path(__file__).with_name("ai_stream_main_composition_ports.py")
MYSQL_FIELDS = ("llm_model_table", "email_config_table", "channel_config_table", "sponsor_config_table", "application_config_table")


def database_facts(settings, checkpoint_schema):
    """Fingerprint all original rows, columns and physical objects without DDL."""
    facts = {}
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT n.nspname,c.relname,c.oid,c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname=ANY(%s) ORDER BY n.nspname,c.relname", (["public", checkpoint_schema],))
        relations = list(cur.fetchall())
        for row in relations:
            oid = row["oid"]
            cur.execute("SELECT attname,atttypid,atttypmod,attnotnull,attidentity,attgenerated FROM pg_attribute "
                "WHERE attrelid=%s AND attnum>0 AND NOT attisdropped ORDER BY attnum", (oid,))
            columns = [dict(column) for column in cur.fetchall()]
            digest = None
            if row["relkind"] == "r":
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                    sql.Identifier(row["nspname"], row["relname"])))
                digest = hashlib.sha256(json.dumps([value["value"] for value in cur.fetchall()]).encode()).hexdigest()
            facts[row["nspname"] + "." + row["relname"]] = {**dict(row), "columns": columns, "rows_sha256": digest}
    return facts


def mysql_database_facts(settings):
    facts = {}
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        for field in MYSQL_FIELDS:
            table = getattr(settings.database, field)
            assert re.fullmatch(r"up_cli_[a-z_]+_[0-9a-f]{16}", table)
            facts[table] = mysql_relation_facts(cur, settings, table)
    return facts


def mysql_relation_facts(cur, settings, table):
    # Physical TABLE_ID/SPACE must survive; SHOW CREATE alone could hide a recreation.
    cur.execute("SELECT TABLE_ID,SPACE FROM information_schema.INNODB_TABLES WHERE NAME=%s",
        (settings.database.mysql_database + "/" + table,))
    identity = cur.fetchone()
    assert identity is not None
    cur.execute(f"SHOW CREATE TABLE {mysql_identifier(table)}")
    structure = dict(cur.fetchone())
    cur.execute(f"SELECT * FROM {mysql_identifier(table)}")
    records = [dict(row) for row in cur.fetchall()]
    rows = sorted(json.dumps(row, default=str, sort_keys=True) for row in records)
    # MySQL 8.0 caches TABLES.AUTO_INCREMENT independently of the real next
    # value. Open the real table above before reading its engine counter; a
    # newly created empty table otherwise reports NULL even with expiry=0.
    # Then restore this pooled session setting.
    # Official reference: 8.0 information_schema_stats_expiry (default 86400).
    cur.execute("SELECT @@session.information_schema_stats_expiry AS value")
    original_expiry = cur.fetchone()["value"]
    try:
        cur.execute("SET SESSION information_schema_stats_expiry=0")
        cur.execute("SELECT AUTO_INCREMENT FROM information_schema.TABLES WHERE TABLE_SCHEMA=%s AND TABLE_NAME=%s",
            (settings.database.mysql_database, table))
        counter = cur.fetchone()["AUTO_INCREMENT"]
    finally:
        cur.execute("SET SESSION information_schema_stats_expiry=%s", (original_expiry,))
    facts = {"identity": dict(identity), "structure": structure, "auto_increment": counter,
        "rows_sha256": hashlib.sha256(json.dumps(rows).encode()).hexdigest()}
    if table == settings.database.application_config_table:
        facts["scoped_rows"] = [{
            "scope_key": row["scope_key"], "config_key": row["config_key"], "revision": row["revision"],
            "payload_sha256": hashlib.sha256(row["payload_json"].encode()).hexdigest(),
            "updated_at": str(row["updated_at"]),
            "row_sha256": hashlib.sha256(json.dumps(row, default=str, sort_keys=True).encode()).hexdigest(),
        } for row in sorted(records, key=lambda row: (row["scope_key"], row["config_key"]))]
    return facts


def assert_mysql_runtime_originals(before, after, model_table, *, application_table=None, application_insert=None):
    assert set(after) == set(before)
    assert (application_table is None) == (application_insert is None)
    if application_table is not None:
        assert application_table in before
    for name, item in before.items():
        assert after[name]["identity"] == item["identity"]
        if name == model_table:
            # The original SDK fixture performs exactly one model upsert.
            # Retain every SHOW CREATE byte except that observed sequence step;
            # the id AUTO_INCREMENT attribute, indexes and table options stay exact.
            previous, current = item["auto_increment"], after[name]["auto_increment"]
            assert current == previous + 1
            original = item["structure"]["Create Table"]
            marker = f") ENGINE=InnoDB AUTO_INCREMENT={previous} "
            assert original.count(marker) == 1
            expected = {**item["structure"], "Create Table": original.replace(
                marker, f") ENGINE=InnoDB AUTO_INCREMENT={current} ", 1)}
            assert after[name]["structure"] == expected
        elif name == application_table:
            assert after[name]["structure"] == item["structure"]
            assert after[name]["auto_increment"] == item["auto_increment"]
            original_rows = {(row["scope_key"], row["config_key"]): row for row in item["scoped_rows"]}
            current_rows = {(row["scope_key"], row["config_key"]): row for row in after[name]["scoped_rows"]}
            assert len(original_rows) == len(item["scoped_rows"])
            assert len(current_rows) == len(after[name]["scoped_rows"])
            identity = (application_insert["scope_key"], application_insert["config_key"])
            assert identity not in original_rows
            assert set(current_rows) == set(original_rows) | {identity}
            assert all(current_rows[key] == row for key, row in original_rows.items())
            inserted = current_rows[identity]
            payload = json.dumps(application_insert["payload"], ensure_ascii=False, allow_nan=False).encode()
            assert {key: value for key, value in inserted.items() if key not in {"updated_at", "row_sha256"}} == {
                "scope_key": identity[0], "config_key": identity[1], "revision": application_insert["revision"],
                "payload_sha256": hashlib.sha256(payload).hexdigest()}
            assert inserted["updated_at"] and inserted["updated_at"] != "None"
            assert len(inserted["row_sha256"]) == 64
            assert after[name]["rows_sha256"] != item["rows_sha256"]
        else:
            assert after[name] == item


async def remove_owned_mysql_login(settings, runtime, role):
    mysql_engine(runtime).dispose()
    deadline = asyncio.get_running_loop().time() + 5
    while True:
        with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT count(*) AS count FROM information_schema.PROCESSLIST WHERE USER=%s", (role,))
            active = cur.fetchone()["count"]
        if not active or asyncio.get_running_loop().time() >= deadline:
            break
        await asyncio.sleep(.05)
    assert active == 0
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT Host FROM mysql.user WHERE User=%s", (role,))
        assert [row["Host"] for row in cur.fetchall()] == ["%"]
        cur.execute("DROP USER %s@'%%'", (role,))
        cur.execute("SELECT 1 FROM mysql.user WHERE User=%s", (role,))
        assert cur.fetchone() is None


@asynccontextmanager
async def preinitialized_runtime_identity(settings, processes):
    """Reuse the original PG/MySQL runtime rights after maintenance or restore."""
    assert re.fullmatch(r"up_(?:execution_cli|formal_restore)_[0-9a-f]{16}", settings.database.postgres_database)
    original_env = processes.env
    runtime = settings.model_copy(deep=True)
    runtime.database.postgres_user = role = "up_main_runtime_" + uuid4().hex[:16]
    runtime.database.postgres_password = secrets.token_hex(24)
    runtime.database.mysql_user = mysql_role = "up_main_mysql_" + uuid4().hex[:16]
    runtime.database.mysql_password = secrets.token_hex(24)
    runtime.database.mysql_preinitialized_components = [
        "model_configs", "application_configs", "channel_configs", "sponsor_configs", "email_configs"]
    runtime.deep_agents.checkpoint_auto_setup = False
    runtime.database.postgres_preinitialized_components = list(COMPONENTS)
    schema = settings.deep_agents.checkpoint_schema
    created, mysql_created, role_oid = False, False, None
    try:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
            assert cur.fetchone() is None
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT").format(
                sql.Identifier(role), sql.Literal(runtime.database.postgres_password)))
            cur.execute("SELECT oid FROM pg_roles WHERE rolname=%s", (role,))
            role_oid = cur.fetchone()["oid"]
            cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(settings.database.postgres_database), sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA public,{} TO {}").format(sql.Identifier(schema), sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO {}").format(sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT USAGE,SELECT,UPDATE ON ALL SEQUENCES IN SCHEMA public TO {}").format(sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT SELECT ON {} TO {}").format(sql.Identifier(schema, "checkpoint_migrations"), sql.Identifier(role)))
            for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(sql.Identifier(schema, table), sql.Identifier(role)))
        created = True
        with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM mysql.user WHERE User=%s", (mysql_role,))
            assert cur.fetchone() is None
            try:
                cur.execute("CREATE USER %s@'%%' IDENTIFIED BY %s", (mysql_role, runtime.database.mysql_password))
            except Exception as exc:
                raise RuntimeError(f"Cannot create owned MySQL runtime login ({type(exc).__name__})") from None
            mysql_created = True
            for field in MYSQL_FIELDS:
                table = getattr(settings.database, field)
                rights = "SELECT" if field in {"sponsor_config_table","email_config_table"} else "SELECT,INSERT,UPDATE,DELETE"
                cur.execute(f"GRANT {rights} ON {mysql_identifier(settings.database.mysql_database)}."
                    f"{mysql_identifier(table)} TO %s@'%%'", (mysql_role,))
        with mysql_raw_connection(runtime) as conn, conn.cursor() as cur:
            cur.execute("SHOW GRANTS")
            grants = [next(iter(row.values())) for row in cur.fetchall()]
            assert len(grants) == 6
            assert sum(row.startswith("GRANT USAGE ON *.* TO ") for row in grants) == 1
            assert sum(row.startswith("GRANT SELECT, INSERT, UPDATE, DELETE ON ") for row in grants) == 3
            assert sum(row.startswith("GRANT SELECT ON ") for row in grants) == 2
        with postgres_connect(runtime) as conn, conn.cursor() as cur:
            cur.execute("SELECT rolsuper,rolcreatedb,rolcreaterole FROM pg_roles WHERE rolname=current_user")
            assert not any(cur.fetchone().values())
            cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS public_create,"
                "has_schema_privilege(current_user,%s,'CREATE') AS checkpoint_create,"
                "has_database_privilege(current_user,current_database(),'CREATE') AS database_create,"
                "has_table_privilege(current_user,%s,'DELETE') AS checkpoint_delete,"
                "has_table_privilege(current_user,%s,'TRUNCATE') AS checkpoint_truncate",
                (schema, schema + ".checkpoints", schema + ".checkpoints"))
            assert not any(cur.fetchone().values())
        processes.env = child_environment(runtime)
        yield runtime
    finally:
        try:
            await processes.close()
            postgres_engine(runtime).dispose()
            try:
                if mysql_created:
                    await remove_owned_mysql_login(settings, runtime, mysql_role)
            finally:
                if created:
                    deadline = asyncio.get_running_loop().time() + 5
                    while True:
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute("SELECT count(*) AS count FROM pg_stat_activity WHERE usename=%s", (role,))
                            active = cur.fetchone()["count"]
                        if not active or asyncio.get_running_loop().time() >= deadline:
                            break
                        await asyncio.sleep(.05)
                    assert active == 0
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute("SELECT oid FROM pg_roles WHERE rolname=%s", (role,))
                        assert cur.fetchone()["oid"] == role_oid
                        cur.execute(sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA public,{} FROM {}").format(sql.Identifier(schema), sql.Identifier(role)))
                        cur.execute(sql.SQL("REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {}").format(sql.Identifier(role)))
                        cur.execute(sql.SQL("REVOKE ALL ON SCHEMA public,{} FROM {}").format(sql.Identifier(schema), sql.Identifier(role)))
                        cur.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM {}").format(sql.Identifier(settings.database.postgres_database), sql.Identifier(role)))
                        cur.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
                        cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
                        assert cur.fetchone() is None
        finally:
            processes.env = original_env


@pytest.mark.asyncio
async def test_exact_preinitialized_release_runs_main_and_both_v2_worker_entries(
        tmp_path, committed_sdk_release, *, runtime_factory=isolated_runtime, runtime_exercise=None):
    release_store, source, reference = committed_sdk_release
    async with runtime_factory(tmp_path) as (settings, processes, queue, objects, owned):
        configure_live_rustfs(settings)
        assert re.fullmatch(r"up_execution_cli_[0-9a-f]{16}", settings.database.postgres_database)
        reference_path = tmp_path / "configured-release.json"
        reference_path.write_text(reference.model_dump_json(), encoding="utf-8")
        settings.deep_agents = DeepAgentsConfig(**{**settings.deep_agents.model_dump(),
            "enabled": True, "checkpoint_enabled": True, "governed_tools_enabled": True,
            "checkpoint_schema": "role_checkpoint_" + uuid4().hex[:16],
            "controlled_case_execution_enabled": True, "new_turns_enabled": False,
            "message_submission_policy": None, "controlled_case_submission_policy": None,
            "release_store": release_store, "release_reference": reference_path,
            "ai_stream_load_enabled": True, "ai_stream_history_enabled": True})
        stream = settings.orchestration.agent_task_stream + ":prepared-v2"
        settings.orchestration.agent_task_v2_stream = stream
        settings.orchestration.agent_task_v2_consumer_group = stream + ":workers"
        settings.database.channel_credential_encryption_key = Fernet.generate_key().decode("ascii")
        processes.env = child_environment(settings)
        maintenance = processes.start("prepared-maintenance-main", "-I", "-B", str(PORTS), str(source), "lifespan", "both")
        assert await processes.wait(maintenance, timeout=180) == 0, "Inspect original maintenance stdout/stderr"
        initialize = processes.start("prepared-maintenance-checkpoints", "-I", "-B", "-c",
            "import runpy,sys;sys.path.insert(0,sys.argv.pop(1));runpy.run_module("
            "'src.cli.initialize_framework_checkpoints',run_name='__main__')",
            str(source / "Agent_Server"), "--postgres-database", settings.database.postgres_database, "--execute")
        assert await processes.wait(initialize, timeout=60) == 0
        metrics = processes.start("prepared-maintenance-metrics", "-I", "-B", "-c",
            "import asyncio,sys;sys.path.insert(0,sys.argv[1]);"
            "from src.core.config import get_settings;"
            "from src.application.performance.perf_metrics_store import PerfMetricsStore;"
            "assert asyncio.run(PerfMetricsStore(get_settings()).initialize());"
            "print('prepared_performance_metrics')",
            str(source / "Agent_Server"))
        assert await processes.wait(metrics, timeout=60) == 0, "Inspect original metrics maintenance stdout/stderr"
        assert (tmp_path / "prepared-maintenance-metrics.stdout").read_text(
            encoding="utf-8").splitlines() == ["prepared_performance_metrics"]
        channels = MySQLChannelConfigStore(settings)
        originals = [channels.create(ChannelConfigCreateRequest(config_name="preserved-"+domain,
            provider="feishu",domain=domain,enabled=False,public_config={"app_id":"owned-disabled-fixture"},
            credentials={"app_secret":"owned-fixture-value"})) for domain in ("feishu","lark")]
        assert all(record.credential_ciphertext and not record.enabled for record in originals)
        with mysql_raw_connection(settings) as conn,conn.cursor() as cur:
            sponsor_table=mysql_identifier(settings.database.sponsor_config_table)
            cur.execute(f"UPDATE {sponsor_table} SET logo_file='preserved-logo.svg',sort_order=7")
            cur.execute(f"INSERT INTO {sponsor_table} (name,logo_file,website_url,enabled) "
                "VALUES ('owned-disabled','disabled.svg','http://127.0.0.1:1',0)")
            conn.commit()
        emails=MySQLEmailConfigStore(settings)
        original_emails=[emails.create(EmailConfigCreateRequest(config_name="preserved-"+provider,
            provider=provider,enabled=False,sender_email=provider+"@example.invalid",
            description="原禁用邮箱",extra_config={"region":"owned-fixture"}))
            for provider in ("agentmail","openmail")]
        assert all(not record.enabled and not record.is_default for record in original_emails)
        redis = Redis.from_url(settings.database.redis_url)
        before = database_facts(settings, settings.deep_agents.checkpoint_schema)
        mysql_before = mysql_database_facts(settings)
        outcomes = []
        try:
            assert not await redis.exists(stream, stream + ":dead_letter")
            async with preinitialized_runtime_identity(settings, processes) as runtime:
                processes.env = child_environment(runtime)
                for mode in ("lifespan", "cli_configuration", "cli_release"):
                    name = "prepared-runtime-" + mode
                    child = processes.start(name, "-I", "-B", str(PORTS), str(source), mode, "both")
                    returncode = await processes.wait(child, timeout=180)
                    assert returncode == 0, "Inspect original restricted child stdout/stderr"
                    lines = (tmp_path / (name + ".stdout")).read_text(encoding="utf-8").splitlines()
                    probes = [json.loads(line) for line in lines if line.startswith('{"probe": "sdk_restored_main"')]
                    assert len(probes) == 1
                    result = probes[0]
                    assert result["release_reference"] == reference.model_dump(mode="json")
                    assert result["mode"] == mode and result["profile"] == "both"
                    assert result["all_src_imports_inside_restored_release"] and result["shared_original_ports"]
                    assert result["mysql_preinitialized_components"] == runtime.database.mysql_preinitialized_components
                    assert result["channel_config_ids"] == [record.id for record in originals]
                    assert result["channel_public_statuses"] == ["disabled","disabled"]
                    assert result["sdk_execution_available"] and result["history_enabled"] and not result["new_admission_enabled"]
                    if mode != "lifespan":
                        assert result["real_empty_queue_once"]
                    assert await redis.xlen(stream) == 0 and await redis.xlen(stream + ":dead_letter") == 0
                    assert database_facts(settings, settings.deep_agents.checkpoint_schema) == before
                    assert mysql_database_facts(settings) == mysql_before
                    assert channels.list_all() == originals
                    assert emails.list_all() == original_emails
                    assert owned == []
                    outcomes.append({"mode": mode, "returncode": returncode, "original_probe": result,
                        "original_database_objects_and_rows_unchanged": True,
                        "original_mysql_objects_and_rows_unchanged": True})
                    (tmp_path / "preinitialized-full-runtime.json").write_text(json.dumps({
                        "release": reference.model_dump(mode="json"), "components": COMPONENTS, "outcomes": outcomes,
                        "mysql_components": runtime.database.mysql_preinitialized_components,
                        "mysql_table_count": len(MYSQL_FIELDS), "mysql_runtime_global_usage_only": True,
                        "mysql_sponsor_select_only": True, "custom_sponsor_and_disabled_row_preserved": True,
                        "mysql_email_select_only": True, "disabled_email_records_preserved": len(original_emails),
                        "disabled_encrypted_channels_preserved": len(originals),
                        "scope": "exact source archive/current dependencies; PG DML/MySQL table-specific rights; real main and empty-queue Worker; no model/Runner"}, indent=2), encoding="utf-8")
                if runtime_exercise is not None:
                    await runtime_exercise(settings, runtime, processes, queue, objects, owned)
        finally:
            await redis.delete(stream, stream + ":dead_letter")
            await redis.aclose()
