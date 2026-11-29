"""Quiesced database relocation for the existing production-process Harness.

External services stay at their original test-owned addresses. This verifies a
PostgreSQL restore against retained assets/queues, not their own restoration.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
from pathlib import Path
import re
from time import monotonic
from uuid import uuid4

from src.infrastructure.sqlalchemy_runtime import mysql_engine, mysql_raw_connection, postgres_engine
from src.runtime.framework_mysql_backup import backup_mysql_tables, restore_mysql_tables
from src.runtime.framework_postgres_backup import backup_postgres_database, restore_postgres_database
from tests.test_execution_worker_cli import child_environment
from tests.test_framework_postgres_backup import database_rows
from tests.postgres_test_database import create_postgres_test_database


def restore_maintenance_settings(settings, maintenance):
    """Keep selected runtime material, using only the explicit maintenance identity.

    The original restore contexts already clone Settings; the prepared runtime
    scope substitutes these same database identities in the opposite direction.
    Neither input is changed, and no credentials are fetched or inferred here.
    """
    selected = settings.model_copy(deep=True)
    for field in ("postgres_user", "postgres_password", "mysql_user", "mysql_password",
        "redis_url", "redis_metrics_url"):
        setattr(selected.database, field, getattr(maintenance.database, field))
    return selected


@asynccontextmanager
async def restored_formal_database(settings, processes, directory: Path, *, commands):
    """Switch only this Harness to a restored DB; preserve every original ID."""
    assert all(child.poll() is not None for child, *_ in processes.children), "Stop owned producers before backup"
    source = settings.model_copy(deep=True)
    source_env = processes.env
    target = source.model_copy(deep=True)
    name = "up_formal_restore_" + uuid4().hex[:16]
    assert re.fullmatch(r"up_formal_restore_[0-9a-f]{16}", name)
    target.database.postgres_database = name
    created = False
    archive = directory / "private-formal-runtime.dump"
    evidence = {"scope": "PostgreSQL restore; retained original MySQL/RustFS/Redis test services",
        "source_database": source.database.postgres_database, "restored_database": name}
    try:
        before = await asyncio.to_thread(database_rows, source)
        reference = await asyncio.to_thread(backup_postgres_database, source, archive, dump_command=commands[0])
        assert reference.command_output.stdout == reference.command_output.stderr == b""
        with postgres_engine(source).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            assert conn.exec_driver_sql("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).first() is None
            create_postgres_test_database(conn, name)
            created = True
        output = await asyncio.to_thread(restore_postgres_database, target, archive, reference,
            restore_command=commands[1])
        assert output.stdout == output.stderr == b""
        after = await asyncio.to_thread(database_rows, target)
        assert after == before
        assert await asyncio.to_thread(database_rows, source) == before
        evidence.update(reference=reference.model_dump(mode="json"), original_tables=before,
            restored_tables=after, original_producers_stopped=True)
        # No source process is allowed back onto the old database. Existing
        # queue payloads, object URIs and immutable release identities stay put.
        settings.database.postgres_database = name
        processes.env = child_environment(settings)
        (directory / "database-restore-evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        yield evidence
    finally:
        try:
            await processes.close()
            if created:
                evidence["final_restored_tables"] = await asyncio.to_thread(database_rows, target)
                evidence["source_unchanged_after_target_consumption"] = (
                    await asyncio.to_thread(database_rows, source) == before)
                assert evidence["source_unchanged_after_target_consumption"]
        finally:
            settings.database.postgres_database = source.database.postgres_database
            processes.env = source_env
            if created:
                postgres_engine(target).dispose()
                with postgres_engine(source).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                    deadline = monotonic() + 5
                    while True:
                        active = conn.exec_driver_sql("SELECT pid FROM pg_stat_activity WHERE datname=%s", (name,)).all()
                        if not active or monotonic() >= deadline:
                            break
                        await asyncio.sleep(.05)
                    assert not active, f"Owned restore database still has live connections: {name}"
                    conn.exec_driver_sql(f'DROP DATABASE "{name}"')
                    assert conn.exec_driver_sql("SELECT 1 FROM pg_database WHERE datname=%s", (name,)).first() is None
                evidence["owned_target_removed_after_no_connections"] = True
                (directory / "database-restore-evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")


def mysql_table_hashes(settings, tables):
    output = {}
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        for name in tables:
            cur.execute("SELECT * FROM `" + name.replace("`", "``") + "`")
            rows = sorted(json.dumps(dict(row), sort_keys=True, ensure_ascii=False, default=str) for row in cur.fetchall())
            output[name] = {"rows": len(rows), "sha256": hashlib.sha256(json.dumps(rows).encode()).hexdigest()}
    return output


@asynccontextmanager
async def restored_formal_mysql(settings, processes, directory: Path, *, tables, tools):
    """Relocate only declared config tables after all owned producers stop."""
    assert all(child.poll() is not None for child, *_ in processes.children), "Stop owned producers before MySQL backup"
    source = settings.model_copy(deep=True)
    source_env = processes.env
    target = source.model_copy(deep=True)
    name = "up_h12_mysql_" + uuid4().hex[:16]
    assert re.fullmatch(r"up_h12_mysql_[0-9a-f]{16}", name)
    target.database.mysql_database = name
    created = restored = False
    evidence = {"scope": "declared original MySQL config tables; external services retained",
        "source_database": source.database.mysql_database, "restored_database": name}
    try:
        before = await asyncio.to_thread(mysql_table_hashes, source, tables)
        reference = await asyncio.to_thread(backup_mysql_tables, source, tables,
            directory / "private-formal-mysql.sql", client_options=tools[2], dump_command=tools[0])
        assert reference.command_output.stdout == reference.command_output.stderr == b""
        with mysql_raw_connection(source) as conn, conn.cursor() as cur:
            cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s", (name,))
            assert cur.fetchone() is None
            cur.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")
            created = True
        output = await asyncio.to_thread(restore_mysql_tables, target, directory / "private-formal-mysql.sql",
            reference, client_options=tools[2], restore_command=tools[1])
        assert output.stdout == output.stderr == b""
        after = await asyncio.to_thread(mysql_table_hashes, target, tables)
        assert after == before
        assert await asyncio.to_thread(mysql_table_hashes, source, tables) == before
        restored = True
        evidence.update(reference=reference.model_dump(mode="json"), original_tables=before, restored_tables=after,
            original_producers_stopped=True)
        settings.database.mysql_database = name
        processes.env = child_environment(settings)
        yield evidence
    finally:
        try:
            await processes.close()
            if restored:
                evidence["final_restored_tables"] = await asyncio.to_thread(mysql_table_hashes, target, tables)
                evidence["source_unchanged_after_target_consumption"] = (
                    await asyncio.to_thread(mysql_table_hashes, source, tables) == before)
                assert evidence["source_unchanged_after_target_consumption"]
        finally:
            settings.database.mysql_database = source.database.mysql_database
            processes.env = source_env
            if created:
                mysql_engine(target).dispose()
                with mysql_raw_connection(source) as conn, conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) AS total FROM information_schema.PROCESSLIST WHERE DB=%s", (name,))
                    assert cur.fetchone()["total"] == 0
                    cur.execute(f"DROP DATABASE `{name}`")
                    cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s", (name,))
                    assert cur.fetchone() is None
                evidence["owned_target_removed_after_no_connections"] = True
            (directory / "mysql-restore-evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
