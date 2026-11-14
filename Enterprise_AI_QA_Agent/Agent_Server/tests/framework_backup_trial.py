"""Quiesced database relocation for the existing production-process Harness.

External services stay at their original test-owned addresses. This verifies a
PostgreSQL restore against retained assets/queues, not their own restoration.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
from pathlib import Path
import re
from time import monotonic
from uuid import uuid4

from src.infrastructure.sqlalchemy_runtime import postgres_engine
from src.runtime.framework_postgres_backup import backup_postgres_database, restore_postgres_database
from tests.test_execution_worker_cli import child_environment
from tests.test_framework_postgres_backup import database_rows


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
            conn.exec_driver_sql(f'CREATE DATABASE "{name}" TEMPLATE template0')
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
