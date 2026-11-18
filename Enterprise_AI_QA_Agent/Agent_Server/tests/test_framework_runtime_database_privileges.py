"""A test-owned login can run fenced checkpoints without maintenance rights."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import threading
from types import SimpleNamespace
from uuid import uuid4

from langgraph.checkpoint.base import empty_checkpoint
from langgraph.graph import END, START, StateGraph
from psycopg import sql
from psycopg.errors import InsufficientPrivilege
import pytest
import pytest_asyncio
from sqlalchemy.exc import ProgrammingError

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.sqlalchemy_runtime import postgres_engine
from src.runtime.postgres_runtime_owner import runtime_owner_table
from src.schemas.runtime_binding import RuntimeCheckpointSource
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness, config, start, DeltaState
from tests.test_framework_postgres_backup import backup_databases, postgres_commands


def checkpoint_rows(h):
    result = {}
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        for table in ("checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"):
            relation = sql.Identifier(h.settings.deep_agents.checkpoint_schema, table)
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (relation.as_string(),))
            oid = cur.fetchone()["oid"]
            cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(relation))
            rows = [row["value"] for row in cur.fetchall()]
            result[table] = (oid, len(rows), hashlib.sha256(json.dumps(rows).encode()).hexdigest())
    return result


@pytest_asyncio.fixture
async def restricted_checkpoint_login(checkpoint_harness, backup_databases):
    h = checkpoint_harness
    assert re.fullmatch(r"up_h12_source_[0-9a-f]{16}", h.settings.database.postgres_database)
    assert re.fullmatch(r"fence_test_[0-9a-f]{32}", h.settings.deep_agents.checkpoint_schema)
    # Original deployment initialization prepares the pinned schema first.
    async with h.provider.open():
        pass
    await h.provider.close()
    role = "up_ckpt_runtime_" + uuid4().hex[:16]
    assert re.fullmatch(r"up_ckpt_runtime_[0-9a-f]{16}", role)
    runtime = h.settings.model_copy(deep=True)
    runtime.deep_agents = runtime.deep_agents.model_copy(update={"checkpoint_auto_setup": False})
    runtime.database.postgres_user = role
    runtime.database.postgres_password = secrets.token_hex(24)
    provider = DeepAgentCheckpointProvider(runtime)
    created = False
    role_oid = None
    schema = h.settings.deep_agents.checkpoint_schema
    data_tables = [sql.Identifier(schema, name) for name in ("checkpoints", "checkpoint_blobs", "checkpoint_writes")]
    migration = sql.Identifier(schema, "checkpoint_migrations")
    owners = [sql.Identifier("public", name) for name in (
        h.settings.database.postgres_session_table, runtime_owner_table(h.settings))]
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
            assert cur.fetchone() is None
            cur.execute(sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT").format(
                sql.Identifier(role), sql.Literal(runtime.database.postgres_password)))
            cur.execute("SELECT oid FROM pg_roles WHERE rolname=%s", (role,))
            role_oid = cur.fetchone()["oid"]
            cur.execute(sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(h.settings.database.postgres_database), sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT USAGE ON SCHEMA {},public TO {}").format(sql.Identifier(schema), sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT SELECT ON TABLE {} TO {}").format(migration, sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON TABLE {} TO {}").format(
                sql.SQL(",").join(data_tables), sql.Identifier(role)))
            cur.execute(sql.SQL("GRANT SELECT,UPDATE ON TABLE {} TO {}").format(
                sql.SQL(",").join(owners), sql.Identifier(role)))
        created = True
        yield SimpleNamespace(h=h, settings=runtime, provider=provider, role=role)
    finally:
        await provider.close()
        postgres_engine(runtime).dispose()
        if created:
            # Only this random role and this fixture's database grants are
            # removed. Never DROP OWNED, terminate other sessions or alter PUBLIC.
            deadline = asyncio.get_running_loop().time() + 5
            while True:
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute("SELECT count(*) AS count FROM pg_stat_activity WHERE usename=%s", (role,))
                    active = cur.fetchone()["count"]
                if not active or asyncio.get_running_loop().time() >= deadline:
                    break
                await asyncio.sleep(.05)
            assert active == 0, "Test-owned runtime login still has open connections"
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute("SELECT oid FROM pg_roles WHERE rolname=%s", (role,))
                assert cur.fetchone()["oid"] == role_oid, "Test role identity changed before cleanup"
                cur.execute(sql.SQL("REVOKE ALL PRIVILEGES ON TABLE {} FROM {}").format(
                    sql.SQL(",").join([migration, *data_tables, *owners]), sql.Identifier(role)))
                cur.execute(sql.SQL("REVOKE ALL PRIVILEGES ON SCHEMA {},public FROM {}").format(
                    sql.Identifier(schema), sql.Identifier(role)))
                cur.execute(sql.SQL("REVOKE CONNECT ON DATABASE {} FROM {}").format(
                    sql.Identifier(h.settings.database.postgres_database), sql.Identifier(role)))
                cur.execute(sql.SQL("DROP ROLE {}").format(sql.Identifier(role)))
                cur.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
                assert cur.fetchone() is None


@pytest.mark.asyncio
async def test_preinitialized_login_runs_original_fenced_writes_without_delete_or_schema_rights(
        restricted_checkpoint_login):
    p = restricted_checkpoint_login
    h = p.h
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT current_user AS role,rolsuper,rolcreatedb,rolcreaterole FROM pg_roles WHERE rolname=current_user")
        identity = cur.fetchone()
        assert identity["role"] == p.role
        assert not any(identity[key] for key in ("rolsuper", "rolcreatedb", "rolcreaterole"))
        cur.execute("SELECT has_schema_privilege(current_user,%s,'CREATE') AS checkpoint_create,"
            "has_schema_privilege(current_user,'public','CREATE') AS public_create,"
            "has_database_privilege(current_user,current_database(),'CREATE') AS database_create,"
            "has_table_privilege(current_user,%s,'DELETE') AS checkpoint_delete,"
            "has_table_privilege(current_user,%s,'TRUNCATE') AS checkpoint_truncate",
            (h.settings.deep_agents.checkpoint_schema,
                f"{h.settings.deep_agents.checkpoint_schema}.checkpoints",
                f"{h.settings.deep_agents.checkpoint_schema}.checkpoints"))
        assert not any(cur.fetchone().values())
    before = checkpoint_rows(h)
    await start(h)
    async with p.provider.open(owner=h.owner.runtime_owner) as writer:
        assert checkpoint_rows(h) == before, "Opening a prepared runtime changed checkpoint stores"
        saved = await writer.aput(config(h), empty_checkpoint(), {}, {})
        await writer.aput_writes(saved, [("result", "restricted-original")], "node", "path")
        original = await writer.aget_tuple(saved)
        assert original.pending_writes == [("node", "result", "restricted-original")]
        with pytest.raises(PermissionError):
            writer.setup()
        with pytest.raises(PermissionError):
            await writer.adelete_thread(h.binding.thread_id)
    # The login itself also lacks DELETE, even without the Python capability.
    with pytest.raises(ProgrammingError) as denied:
        with postgres_connect(p.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DELETE FROM {} WHERE false").format(
                sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoints")))
    assert isinstance(denied.value.orig, InsufficientPrivilege)
    persisted = checkpoint_rows(h)
    await p.provider.close()
    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    async with p.provider.open(source=source) as reader:
        assert await reader.aget_tuple(saved) == original
        with pytest.raises(PermissionError):
            await reader.aput(config(h), empty_checkpoint(), {}, {})
        with pytest.raises(PermissionError):
            await reader.adelete_thread(h.binding.thread_id)
    assert checkpoint_rows(h) == persisted


@pytest.mark.asyncio
async def test_preinitialized_login_preserves_official_delta_graph_after_pool_restart(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    h = p.h
    calls = []
    builder = StateGraph(DeltaState)

    def first(state):
        calls.append("first")
        return {"events": ["first"]}

    def second(state):
        calls.append("second")
        return {"events": ["second"]}

    builder.add_node("a-first", first)
    builder.add_node("z-second", second)
    for name in ("a-first", "z-second"):
        builder.add_edge(START, name)
        builder.add_edge(name, END)
    await start(h)
    async with p.provider.open(owner=h.owner.runtime_owner) as saver:
        graph = builder.compile(checkpointer=saver)
        returned = await graph.ainvoke({"events": ["input"]}, config(h), durability="sync")
        assert returned == {"events": ["input", "first", "second"]}
        assert (await graph.aget_state(config(h))).values == returned
    await p.provider.close()
    persisted = checkpoint_rows(h)
    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    async with p.provider.open(source=source) as reader:
        graph = builder.compile(checkpointer=reader)
        assert (await graph.aget_state(config(h))).values == returned
        history = [item async for item in graph.aget_state_history(config(h))]
        assert len(history) >= 3 and history[0].values == returned
    assert sorted(calls) == ["first", "second"], "Reading restored state executed a graph node"
    assert checkpoint_rows(h) == persisted


@pytest.mark.asyncio
async def test_preinitialized_verification_cancellation_settles_before_pool_disposal(
        restricted_checkpoint_login, monkeypatch):
    p = restricted_checkpoint_login
    entered, release, finished = threading.Event(), threading.Event(), threading.Event()
    original = p.provider._verify_schema
    pools = []

    def held_verification():
        pools.append(p.provider._pool)
        entered.set()
        try:
            assert release.wait(10), "Verification gate was not released"
            assert not pools[0].closed, "Cancelled readiness abandoned its running thread"
            original()
        finally:
            finished.set()

    monkeypatch.setattr(p.provider, "_verify_schema", held_verification)

    async def opening():
        async with p.provider.open(owner=p.h.owner.runtime_owner):
            pytest.fail("Cancelled readiness yielded runtime authority")

    before = checkpoint_rows(p.h)
    task = asyncio.create_task(opening())
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        task.cancel("cancel prepared readiness")
        await asyncio.sleep(.05)
        assert not task.done(), "Readiness cancellation abandoned the verification thread"
        release.set()
        with pytest.raises(asyncio.CancelledError, match="cancel prepared readiness"):
            await task
        assert finished.is_set() and pools[0].closed
        assert p.provider._pool is None and p.provider._saver is None and not p.provider._initialized
        assert checkpoint_rows(p.h) == before
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("unready", ["missing", "migration", "table"])
async def test_preinitialized_mode_rejects_unready_schema_without_repairing_it(checkpoint_harness, unready):
    h = checkpoint_harness
    if unready != "missing":
        async with h.provider.open():
            pass
        await h.provider.close()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if unready == "migration":
                cur.execute(sql.SQL("DELETE FROM {} WHERE v=(SELECT max(v) FROM {})").format(
                    sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoint_migrations"),
                    sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoint_migrations")))
            else:
                cur.execute(sql.SQL("DROP TABLE {}").format(
                    sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoint_writes")))
    settings = h.settings.model_copy(deep=True)
    settings.deep_agents = settings.deep_agents.model_copy(update={"checkpoint_auto_setup": False})
    provider = DeepAgentCheckpointProvider(settings)

    def observed():
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute("SELECT c.relname,c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
                "WHERE n.nspname=%s ORDER BY c.relname", (h.settings.deep_agents.checkpoint_schema,))
            relations = list(cur.fetchall())
            cur.execute("SELECT to_regclass(%s) AS relation",
                (f"{h.settings.deep_agents.checkpoint_schema}.checkpoint_migrations",))
            migrations = []
            if cur.fetchone()["relation"] is not None:
                cur.execute(sql.SQL("SELECT v FROM {} ORDER BY v").format(
                    sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoint_migrations")))
                migrations = list(cur.fetchall())
            return relations, migrations

    before = observed()
    try:
        with pytest.raises(ValueError, match="preinitialized"):
            async with provider.open(owner=h.owner.runtime_owner):
                pytest.fail("Runtime accepted an unready checkpoint schema")
        assert provider._pool is None and provider._saver is None and not provider._initialized
        assert observed() == before, "Runtime attempted a checkpoint migration or schema repair"
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_checkpoint_maintenance_cli_initializes_only_when_explicit(checkpoint_harness, tmp_path):
    h = checkpoint_harness
    env = {key: value for key, value in os.environ.items()
        if key.upper().split("__")[0] not in {"DATABASE", "DEEP_AGENTS"}}
    settings = h.settings.model_copy(deep=True)
    settings.deep_agents = settings.deep_agents.model_copy(update={"checkpoint_auto_setup": False})
    env.update(DATABASE=settings.database.model_dump_json(), DEEP_AGENTS=settings.deep_agents.model_dump_json(),
        PYTHONIOENCODING="utf-8")

    async def command(label, execute=False):
        args = [sys.executable, "-m", "src.cli.initialize_framework_checkpoints",
            "--postgres-database", settings.database.postgres_database]
        if execute:
            args += ["--execute"]
        result = await asyncio.to_thread(subprocess.run, args, env=env,
            cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=60)
        (tmp_path / (label + ".stdout")).write_bytes(result.stdout)
        (tmp_path / (label + ".stderr")).write_bytes(result.stderr)
        return result

    preview = await command("missing-preview")
    assert preview.returncode == 1 and not preview.stdout
    assert b"framework_checkpoint_initialization_failed error_type=ValueError" in preview.stderr
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1 FROM pg_namespace WHERE nspname=%s", (h.settings.deep_agents.checkpoint_schema,))
        assert cur.fetchone() is None
    initialized = await command("initialize", execute=True)
    assert initialized.returncode == 0, (initialized.stdout, initialized.stderr)
    assert json.loads(initialized.stdout) == {"execute": True, "schema": settings.deep_agents.checkpoint_schema,
        "status": "initialized"}
    before = checkpoint_rows(h)
    for label, execute in (("prepared-preview", False), ("repeat", True)):
        result = await command(label, execute)
        assert result.returncode == 0, (result.stdout, result.stderr)
        assert json.loads(result.stdout)["status"] == ("initialized" if execute else "verified")
        assert checkpoint_rows(h) == before


def test_checkpoint_auto_setup_defaults_and_serialized_opt_out():
    from src.core.config import DeepAgentsConfig

    assert DeepAgentsConfig().checkpoint_auto_setup is True
    config_value = DeepAgentsConfig.model_validate({"checkpoint_auto_setup": False})
    assert config_value.model_dump()["checkpoint_auto_setup"] is False
