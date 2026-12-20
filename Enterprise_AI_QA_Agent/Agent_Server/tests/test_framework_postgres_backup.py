"""Full PostgreSQL archives and the existing approval consumer in a new database.

Only test-created databases are dumped/restored.  Tools run in an already
running container when FRAMEWORK_BACKUP_POSTGRES_CONTAINER is explicitly set.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace
from typing import Literal
from uuid import uuid4

from deepagents import create_deep_agent
from langchain_core.messages import AIMessage, messages_to_dict
from psycopg import sql
import pytest
import pytest_asyncio

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.application.runtime.tool_job_service import ToolJobService
from src.core.config import get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.sqlalchemy_runtime import postgres_engine
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.runtime_binding import RuntimeCheckpointSource
from src.schemas.session import ApprovalDecisionRequest
from tests.live_postgres_config import LivePostgresTestConfig
from tests.postgres_test_cleanup import wait_for_owned_database_disconnect
from tests.postgres_test_database import create_postgres_test_database
from tests.test_agent_task_dispatch import harness, build_services
from tests.test_framework_checkpoint_fencing import checkpoint_harness, config
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_continuation import continuation_harness, claim_decision, receipt
from tests.test_framework_approval_runtime import runtime_harness, build_runtime
from tests.test_framework_tool_bridge import Model
from tests.test_runtime_binding_persistence import make_command


def postgres_container_target() -> tuple[str, int]:
    container = os.getenv("FRAMEWORK_BACKUP_POSTGRES_CONTAINER", "").strip()
    port = int(os.getenv("FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT", "5432"))
    return container, port


def backup_cli_options(command: Literal["postgres", "inventory", "restore"]) -> list[str]:
    container, port = postgres_container_target()
    options = []
    if container:
        prefix = "--docker" if command == "postgres" else "--postgres-docker"
        options.extend([f"{prefix}-container", container, f"{prefix}-port", str(port)])
    if command == "restore":
        mysql = os.getenv("FRAMEWORK_BACKUP_MYSQL_CONTAINER", "").strip()
        if mysql:
            options.extend(["--mysql-docker-container", mysql])
    return options


@pytest.fixture
def postgres_commands():
    if not LivePostgresTestConfig().run_live_postgres_tests:
        pytest.skip("requires real PostgreSQL and Redis")
    container, container_port = postgres_container_target()
    if container:
        from src.cli.framework_postgres_backup import native_postgres_command
        return (native_postgres_command("pg_dump", container, container_port=container_port),
            native_postgres_command("pg_restore", container, container_port=container_port))
    dump, restore = shutil.which("pg_dump"), shutil.which("pg_restore")
    assert dump and restore, "Select installed PostgreSQL tools or an existing container; this test starts no service"
    return (dump,), (restore,)


@pytest.fixture(autouse=True)
def backup_databases(monkeypatch, postgres_commands):
    from tests import test_agent_task_dispatch as dispatch

    base = get_settings().model_copy(deep=True)
    names = tuple(f"up_h12_{kind}_{uuid4().hex[:16]}" for kind in ("source", "target"))
    settings = base.model_copy(deep=True)
    settings.database.postgres_database = names[0]
    created = []
    try:
        with postgres_engine(base).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            for name in names:
                assert re.fullmatch(r"up_h12_(source|target)_[0-9a-f]{16}", name)
                assert conn.exec_driver_sql("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).first() is None
                create_postgres_test_database(conn, name)
                created.append(name)
        monkeypatch.setattr(dispatch, "get_settings", lambda: settings)
        from src.application.projects.project_store import PostgresProjectStore

        asyncio.run(PostgresProjectStore(settings).initialize())
        yield SimpleNamespace(source=settings, target_name=names[1])
    finally:
        for name in reversed(created):
            selected = base.model_copy(deep=True)
            selected.database.postgres_database = name
            postgres_engine(selected).dispose()
            with postgres_engine(base).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                wait_for_owned_database_disconnect(conn, name)
                conn.exec_driver_sql(f'DROP DATABASE "{name}"')
                assert conn.exec_driver_sql("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).first() is None


def target_settings(h, pair):
    selected = h.settings.model_copy(deep=True)
    selected.database.postgres_database = pair.target_name
    return selected


def test_owned_backup_databases_preserve_source_encoding_locale_and_unicode(backup_databases):
    base = get_settings()
    with postgres_connect(base) as connection, connection.cursor() as cur:
        cur.execute("SELECT pg_encoding_to_char(encoding) AS encoding,datcollate,datctype "
            "FROM pg_database WHERE datname=current_database()")
        expected = cur.fetchone()
    assert expected["encoding"] == "UTF8"
    for database in (backup_databases.source.database.postgres_database, backup_databases.target_name):
        selected = base.model_copy(deep=True)
        selected.database.postgres_database = database
        with postgres_connect(selected) as connection, connection.cursor() as cur:
            cur.execute("SELECT pg_encoding_to_char(encoding) AS encoding,datcollate,datctype "
                "FROM pg_database WHERE datname=current_database()")
            assert cur.fetchone() == expected
            cur.execute("SELECT %s::text AS original", ("原始审批与证据😀",))
            assert cur.fetchone()["original"] == "原始审批与证据😀"


def database_rows(settings):
    """Hash every real user table, including bytea, JSONB and original tokens.

    Raw private rows are never printed or saved as diagnostic logs.
    """
    output = {}
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT n.nspname,c.relname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE c.relkind IN ('r','p') AND n.nspname NOT IN ('pg_catalog','information_schema') "
            "AND n.nspname NOT LIKE 'pg_toast%%' ORDER BY n.nspname,c.relname")
        tables = [(row["nspname"], row["relname"]) for row in cur.fetchall()]
        for schema, name in tables:
            cur.execute(sql.SQL("SELECT row_to_json(original)::text AS value FROM {} original")
                .format(sql.Identifier(schema, name)).as_string())
            rows = sorted(row["value"] for row in cur.fetchall())
            output[schema + "." + name] = (len(rows), hashlib.sha256(json.dumps(rows).encode()).hexdigest())
    return output


READ_RESTORED = r'''
import asyncio, hashlib, json, os
from deepagents import create_deep_agent
from langchain_core.messages import AIMessage, messages_to_dict
from src.core.config import get_settings
from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.schemas.runtime_binding import RuntimeCheckpointSource
from tests.test_framework_tool_bridge import Model

def forbidden(*args, **kwargs):
    raise AssertionError("Backup inspection must not invoke a model")

async def inspect():
    source = RuntimeCheckpointSource.model_validate_json(os.environ["FRAMEWORK_BACKUP_READ_SOURCE"])
    Model._generate = forbidden
    provider = DeepAgentCheckpointProvider(get_settings())
    try:
        async with provider.open(source=source) as reader:
            graph = create_deep_agent(model=Model(responses=[AIMessage(content="unused")]), tools=[], checkpointer=reader)
            state = await graph.aget_state({"configurable": {"thread_id": source.binding.thread_id, "checkpoint_ns": ""}})
            payload = json.dumps(messages_to_dict(state.values["messages"]), sort_keys=True, default=str).encode()
            print(json.dumps({"messages_sha256": hashlib.sha256(payload).hexdigest(),
                "checkpoint_id": state.config["configurable"]["checkpoint_id"],
                "task_ids": [task.id for task in state.tasks]}))
    finally:
        await provider.close()

asyncio.run(inspect())
'''


def inspect_in_new_process(settings, source, directory):
    env = {key: value for key, value in os.environ.items()
        if key.upper().split("__")[0] not in {"DATABASE", "DEEP_AGENTS"}}
    env.update(DATABASE=json.dumps(settings.database.model_dump(mode="json")),
        DEEP_AGENTS=json.dumps(settings.deep_agents.model_dump(mode="json")),
        FRAMEWORK_BACKUP_READ_SOURCE=source.model_dump_json())
    result = subprocess.run([sys.executable, "-c", READ_RESTORED], env=env,
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=45)
    (directory / "restored-reader.stdout").write_bytes(result.stdout)
    (directory / "restored-reader.stderr").write_bytes(result.stderr)
    assert result.returncode == 0, (result.stdout, result.stderr)
    return json.loads(result.stdout)


@pytest.mark.asyncio
async def test_full_archive_restores_original_partial_approval_and_existing_consumer(
    runtime_harness, backup_databases, postgres_commands, tmp_path, monkeypatch,
):
    h = runtime_harness
    h.sessions._runtime_service = h.runtime
    monitor = asyncio.create_task(asyncio.Event().wait())
    try:
        b = await claim_decision(h)
        partial = await h.sessions.execute_claimed_approval(b, ownership_monitor=monitor)
        assert partial.session.status.value == "waiting_approval"
        await h.tasks.finish(b, status="completed", result_status="waiting_approval")
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)
    assert h.effects == [("B", h.proposals["B"].job.id)]
    original_receipt = receipt(h)
    assert original_receipt.applied_at is not None and receipt(h, "A") is None
    source = RuntimeCheckpointSource.model_validate(b.runtime_owner.model_dump(exclude={"owner_token"}))
    async with h.provider.open(source=source) as reader:
        graph = create_deep_agent(model=Model(responses=[AIMessage(content="unused")]), tools=[], checkpointer=reader)
        before = await graph.aget_state(config(h))
    originals = database_rows(h.settings)

    from src.runtime.framework_postgres_backup import backup_postgres_database, restore_postgres_database

    archive = tmp_path / "private-runtime.dump"
    reference = await asyncio.to_thread(backup_postgres_database, h.settings, archive,
        dump_command=postgres_commands[0])
    assert reference.command_output.stdout == reference.command_output.stderr == b""
    target = target_settings(h, backup_databases)
    assert database_rows(target) == {}
    await asyncio.to_thread(restore_postgres_database, target, archive, reference,
        restore_command=postgres_commands[1])
    assert database_rows(target) == originals
    assert database_rows(h.settings) == originals
    assert h.effects == [("B", h.proposals["B"].job.id)]
    observed = await asyncio.to_thread(inspect_in_new_process, target, source, tmp_path)
    assert observed == {"messages_sha256": hashlib.sha256(json.dumps(
        messages_to_dict(before.values["messages"]), sort_keys=True, default=str).encode()).hexdigest(),
        "checkpoint_id": before.config["configurable"]["checkpoint_id"],
        "task_ids": [task.id for task in before.tasks]}
    assert database_rows(target) == originals

    restored = SimpleNamespace(**vars(h))
    restored.settings = target
    restored.store, restored.tasks, restored.sessions, restored.dispatcher = build_services(target, object(), h.resources)
    restored.jobs = ToolJobService(PostgresToolJobStore(target))
    restored.provider = DeepAgentCheckpointProvider(target)
    restored.effects = []
    build_runtime(restored)
    restored.sessions._runtime_service = restored.runtime
    calls = []
    generate = Model._generate

    def observe(model, *args, **kwargs):
        calls.append("model")
        return generate(model, *args, **kwargs)

    monkeypatch.setattr(Model, "_generate", observe)
    try:
        async with restored.provider.open(source=source) as reader:
            graph = create_deep_agent(model=Model(responses=[AIMessage(content="unused")]), tools=[], checkpointer=reader)
            after = await graph.aget_state(config(h))
        assert messages_to_dict(after.values["messages"]) == messages_to_dict(before.values["messages"])
        assert after.config == before.config and after.tasks == before.tasks and after.next == before.next
        assert receipt(restored) == original_receipt and calls == [] and restored.effects == []
        original_message = next(message for message in (await h.store.get_session(h.session_id)).messages
            if message.metadata.get("tool_call_id"))
        a = await claim_decision(restored, key="A")
        assert a.runtime_owner.owner_epoch > b.runtime_owner.owner_epoch and a.attempt_id != b.attempt_id
        monitor = asyncio.create_task(asyncio.Event().wait())
        try:
            final = await restored.sessions.execute_claimed_approval(a, ownership_monitor=monitor)
            await restored.tasks.finish(a, status="completed", result_status="completed")
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        assert final.session.status.value == "completed" and final.output.content == "finished"
        assert restored.effects == [("A", h.proposals["A"].job.id)] and calls == ["model"]
        assert receipt(restored) == original_receipt
        saved = await restored.store.get_session(h.session_id)
        assert next(message for message in saved.messages if message.id == original_message.id) == original_message
        assert len([message for message in saved.messages if message.metadata.get("tool_call_id")]) == 2
        assert saved.metadata["pending_turn"] == {}
        assert receipt(restored, "A").applied_at is not None
        command = make_command(restored, h.binding).model_copy(update={
            "operation": "approval_resume", "reference_id": h.proposals["B"].approval.id})
        replay = await restored.tasks.submit_approval_v2(command, h.proposals["B"].approval.id,
            ApprovalDecisionRequest(decision="approved", reason="duplicate after restore"))
        assert replay.id == b.id and replay.status == "completed" and replay.attempt_id == b.attempt_id
        assert restored.effects == [("A", h.proposals["A"].job.id)] and calls == ["model"]
        assert database_rows(h.settings) == originals
    finally:
        await restored.provider.close()


def test_exported_snapshot_keeps_business_and_checkpoint_rows_at_one_point(
    backup_databases, postgres_commands, tmp_path, monkeypatch,
):
    from src.runtime import framework_postgres_backup as backup

    source = backup_databases.source
    target = source.model_copy(deep=True)
    target.database.postgres_database = backup_databases.target_name
    with postgres_connect(source) as conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE backup_business (id integer PRIMARY KEY, value text NOT NULL)")
        cur.execute("CREATE SCHEMA backup_checkpoint")
        cur.execute("CREATE TABLE backup_checkpoint.pending_write (id integer PRIMARY KEY, value bytea NOT NULL)")
        cur.execute("INSERT INTO backup_business VALUES (1,'before')")
        cur.execute("INSERT INTO backup_checkpoint.pending_write VALUES (1,%s)", (b"before",))
    before = database_rows(source)
    run = subprocess.run
    writes = []

    def write_after_snapshot(command, **kwargs):
        if any(str(arg).startswith("--snapshot=") for arg in command):
            with postgres_connect(source) as conn, conn.cursor() as cur:
                cur.execute("UPDATE backup_business SET value='after'")
                cur.execute("UPDATE backup_checkpoint.pending_write SET value=%s", (b"after",))
            writes.append("committed after snapshot")
        return run(command, **kwargs)

    monkeypatch.setattr(backup.subprocess, "run", write_after_snapshot)
    archive = tmp_path / "concurrent.dump"
    reference = backup.backup_postgres_database(source, archive, dump_command=postgres_commands[0])
    assert writes == ["committed after snapshot"] and database_rows(source) != before
    restored = backup.restore_postgres_database(target, archive, reference, restore_command=postgres_commands[1])
    assert restored.stdout == restored.stderr == b""
    assert database_rows(target) == before


def test_failed_dump_retains_both_streams_and_never_publishes_partial_data(backup_databases, tmp_path, caplog):
    from src.runtime.framework_postgres_backup import backup_postgres_database, PostgresBackupProcessError

    archive = tmp_path / "failed.dump"
    command = (sys.executable, "-c",
        "import sys; sys.stdout.buffer.write(b'partial-private-archive'); "
        "sys.stderr.buffer.write(b'private-failure-diagnostic'); sys.exit(23)")
    with pytest.raises(PostgresBackupProcessError) as error:
        backup_postgres_database(backup_databases.source, archive, dump_command=command)
    assert error.value.returncode == 23
    assert error.value.stdout == b"partial-private-archive"
    assert error.value.stderr == b"private-failure-diagnostic"
    assert not archive.exists() and not list(tmp_path.glob(".postgres-backup-*"))
    assert "partial-private-archive" not in caplog.text and "private-failure-diagnostic" not in caplog.text


@pytest.mark.parametrize("rejection", ["occupied", "occupied_enum", "digest", "mid_restore"])
def test_rejected_restore_leaves_target_and_source_unchanged(
    backup_databases, postgres_commands, tmp_path, rejection,
):
    from src.runtime.framework_postgres_backup import (
        backup_postgres_database, restore_postgres_database, PostgresBackupProcessError,
    )

    source = backup_databases.source
    target = source.model_copy(deep=True)
    target.database.postgres_database = backup_databases.target_name
    with postgres_connect(source) as conn, conn.cursor() as cur:
        cur.execute("CREATE FUNCTION restore_source_only(integer) RETURNS boolean LANGUAGE sql AS "
            "'SELECT current_database() NOT LIKE ''up_h12_target_%%''' ")
        cur.execute("CREATE TABLE backup_payload (id integer PRIMARY KEY, private_value text NOT NULL "
            ", CHECK (restore_source_only(id)))")
        cur.execute("INSERT INTO backup_payload VALUES (1,'retain')")
    archive = tmp_path / "protected.dump"
    reference = backup_postgres_database(source, archive, dump_command=postgres_commands[0])
    originals = database_rows(source)
    if rejection == "occupied":
        with postgres_connect(target) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE preserve_me (id integer)")
            cur.execute("INSERT INTO preserve_me VALUES (17)")
    elif rejection == "occupied_enum":
        with postgres_connect(target) as conn, conn.cursor() as cur:
            cur.execute("CREATE TYPE preserve_my_type AS ENUM ('original')")
    elif rejection == "digest":
        raw = archive.read_bytes()
        archive.write_bytes(raw[:-1] + bytes([raw[-1] ^ 1]))
    before = database_rows(target)
    error_type = PostgresBackupProcessError if rejection == "mid_restore" else ValueError
    with pytest.raises(error_type) as error:
        restore_postgres_database(target, archive, reference, restore_command=postgres_commands[1])
    if rejection == "mid_restore":
        assert b"check constraint" in error.value.stderr
        # pg_restore really created source schema/functions before COPY failed.
        # Single-transaction rollback must remove those too.
        with postgres_connect(target) as conn, conn.cursor() as cur:
            cur.execute("SELECT to_regprocedure('restore_source_only(integer)') AS function")
            assert cur.fetchone()["function"] is None
    assert database_rows(target) == before
    assert database_rows(source) == originals
    if rejection == "occupied_enum":
        with postgres_connect(target) as conn, conn.cursor() as cur:
            cur.execute("SELECT enumlabel FROM pg_enum WHERE enumtypid='preserve_my_type'::regtype")
            assert [row["enumlabel"] for row in cur.fetchall()] == ["original"]


def test_operator_cli_dumps_and_restores_the_whole_isolated_database(
    backup_databases, postgres_commands, tmp_path,
):
    source = backup_databases.source
    target = source.model_copy(deep=True)
    target.database.postgres_database = backup_databases.target_name
    with postgres_connect(source) as conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE cli_backup_sample (id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, "
            "value bytea NOT NULL)")
        cur.execute("INSERT INTO cli_backup_sample(value) VALUES (%s)", (b"preserved\x00bytes",))
    env = {key: value for key, value in os.environ.items() if key.upper().split("__")[0] != "DATABASE"}
    env["DATABASE"] = json.dumps(source.database.model_dump(mode="json"))
    archive, reference = tmp_path / "cli.dump", tmp_path / "cli-reference.json"
    options = backup_cli_options("postgres")
    command = [sys.executable, "-m", "src.cli.framework_postgres_backup"]
    for operation in ("dump", "restore"):
        result = subprocess.run([*command, operation, "--archive", str(archive), "--reference", str(reference),
            *options, *(["--database", backup_databases.target_name] if operation == "restore" else [])],
            env=env, cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=60)
        assert result.returncode == 0, (result.stdout, result.stderr)
        observed = json.loads(result.stdout)
        assert observed["archive_sha256"] == hashlib.sha256(archive.read_bytes()).hexdigest()
        assert source.database.postgres_password.encode() not in result.stdout + result.stderr
        assert b"lease_token" not in result.stdout + result.stderr
    assert database_rows(target) == database_rows(source)
    with postgres_connect(target) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO cli_backup_sample(value) VALUES (%s) RETURNING id", (b"next",))
        assert cur.fetchone()["id"] == 2
