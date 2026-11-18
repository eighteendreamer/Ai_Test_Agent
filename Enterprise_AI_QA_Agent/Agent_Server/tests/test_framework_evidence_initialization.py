"""Explicit maintenance creates empty evidence stores without executing work."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from psycopg import sql

from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.core.config import get_settings
from src.infrastructure.postgres_identifiers import derived_postgres_table
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
from src.schemas.memory import MemoryWriteRequest
from tests.live_postgres_config import LivePostgresTestConfig
from tests.test_memory_embedding_backfill_receipts import Provider
from tests.test_resource_cleanup_worker import expired_lease


@pytest_asyncio.fixture
async def evidence_stores():
    if not LivePostgresTestConfig().run_live_postgres_tests:
        pytest.skip("requires real PostgreSQL")
    settings = get_settings().model_copy(deep=True)
    suffix = uuid4().hex[:12]
    settings.database.postgres_memory_table = "evidence_memory_" + suffix
    settings.database.postgres_resource_cleanup_table = "evidence_cleanup_" + suffix
    memory = PostgresVectorMemoryStore(settings)
    tables = {
        "memory_embedding_operations": derived_postgres_table(settings.database.postgres_memory_table, "emb_ops"),
        "memory_vector_replicas": derived_postgres_table(settings.database.postgres_memory_table, "vec_replicas"),
        "memory_vector_queries": derived_postgres_table(settings.database.postgres_memory_table, "vec_queries"),
        "memory_vector_repairs": derived_postgres_table(settings.database.postgres_memory_table, "vec_repairs"),
        "resource_cleanup": settings.database.postgres_resource_cleanup_table,
        "resource_cleanup_query": derived_postgres_table(settings.database.postgres_resource_cleanup_table, "query"),
    }
    try:
        await memory.initialize()
        await memory.write(MemoryWriteRequest(content="private-existing-maintenance-source"))
        yield SimpleNamespace(settings=settings, memory=memory, tables=tables)
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            for table in reversed([settings.database.postgres_memory_table, *tables.values()]):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_evidence(h):
    result = {}
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY")
        for label, table in {"memory": h.settings.database.postgres_memory_table, **h.tables}.items():
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = None
            if oid is not None:
                cur.execute(sql.SQL("SELECT to_jsonb(t)::text AS row FROM {} t ORDER BY 1").format(sql.Identifier(table)))
                rows = tuple(item["row"] for item in cur.fetchall())
            result[label] = (oid, rows)
    return result


async def initialize_cli(h, tmp_path, label, *, scope="all", execute=False):
    environment = {key: value for key, value in os.environ.items()
        if key.upper().split("__")[0] not in {"DATABASE", "DEEP_AGENTS"}}
    environment.update(DATABASE=h.settings.database.model_dump_json(), PYTHONIOENCODING="utf-8")
    command = [sys.executable, "-m", "src.cli.initialize_framework_evidence",
        "--postgres-database", h.settings.database.postgres_database, "--scope", scope]
    if execute:
        command.append("--execute")
    result = await asyncio.to_thread(subprocess.run, command, env=environment,
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=60)
    (tmp_path / (label + ".stdout")).write_bytes(result.stdout)
    (tmp_path / (label + ".stderr")).write_bytes(result.stderr)
    assert b"private-existing-maintenance-source" not in result.stdout + result.stderr
    return result


@pytest.mark.asyncio
async def test_explicit_cli_previews_then_initializes_empty_journals_idempotently(evidence_stores, tmp_path):
    h = evidence_stores
    before = physical_evidence(h)
    assert all(before[label] == (None, None) for label in h.tables)
    preview = await initialize_cli(h, tmp_path, "preview")
    assert preview.returncode == 0, (preview.stdout, preview.stderr)
    report = json.loads(preview.stdout)
    assert report["execute"] is False and report["status"] == "inspected"
    assert report["before"] == report["after"] == dict.fromkeys(h.tables, False)
    assert physical_evidence(h) == before

    initialized = await initialize_cli(h, tmp_path, "initialize", execute=True)
    assert initialized.returncode == 0, (initialized.stdout, initialized.stderr)
    report = json.loads(initialized.stdout)
    assert report["status"] == "initialized" and report["execute"] is True
    assert report["before"] == dict.fromkeys(h.tables, False)
    assert report["after"] == dict.fromkeys(h.tables, True)
    assert b"framework_evidence_initialization_completed" in initialized.stderr
    after = physical_evidence(h)
    assert after["memory"] == before["memory"]
    assert all(after[label][0] is not None and after[label][1] == () for label in h.tables)

    repeated = await initialize_cli(h, tmp_path, "repeat", execute=True)
    assert repeated.returncode == 0, (repeated.stdout, repeated.stderr)
    assert json.loads(repeated.stdout)["before"] == report["after"]
    assert physical_evidence(h) == after, "Existing table identities and rows must remain unchanged"


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["memory", "resource-cleanup"])
async def test_cli_only_initializes_explicit_scope(evidence_stores, tmp_path, scope):
    h = evidence_stores
    before = physical_evidence(h)
    result = await initialize_cli(h, tmp_path, "scope", scope=scope, execute=True)
    assert result.returncode == 0, (result.stdout, result.stderr)
    selected = {label for label in h.tables if label.startswith("memory") == (scope == "memory")}
    report = json.loads(result.stdout)
    assert report["scope"] == scope
    assert report["after"] == dict.fromkeys(selected, True)
    after = physical_evidence(h)
    for label in h.tables:
        if label in selected:
            assert after[label][0] is not None and after[label][1] == ()
        else:
            assert after[label] == before[label] == (None, None)
    assert after["memory"] == before["memory"]


@pytest.mark.asyncio
async def test_initialization_preserves_real_unknown_backfill_and_cleanup_receipts(evidence_stores, tmp_path):
    h = evidence_stores
    provider = Provider(unknown=True)
    with pytest.raises(ConnectionError):
        await MemoryRuntimeService(h.memory, embedding_runtime_service=provider).backfill_missing_embeddings(execute=True)
    cleanup = PostgresResourceCleanupStore(h.settings)
    await cleanup.initialize()
    lease = expired_lease("docker", "fixture-slot", "a" * 64)
    await cleanup.begin("fixture-cleanup", lease, worker_id="fixture-worker")
    before = physical_evidence(h)
    assert before["memory_embedding_operations"][1] and before["resource_cleanup"][1]
    result = await initialize_cli(h, tmp_path, "existing", execute=True)
    assert result.returncode == 0, (result.stdout, result.stderr)
    after = physical_evidence(h)
    for label in before:
        if before[label][0] is not None:
            assert after[label] == before[label]
        else:
            assert after[label][0] is not None and after[label][1] == ()
    assert len(provider.calls) == 1


@pytest.mark.asyncio
async def test_memory_maintenance_reuses_concurrent_first_use_lock(evidence_stores, monkeypatch):
    h = evidence_stores
    before = physical_evidence(h)
    barrier = Barrier(2, timeout=15)
    original = h.memory._embedding_operations.initialize

    def together(cur):
        barrier.wait()
        return original(cur)

    monkeypatch.setattr(h.memory._embedding_operations, "initialize", together)
    await asyncio.gather(h.memory.initialize_evidence(), h.memory.initialize_evidence())
    after = physical_evidence(h)
    assert after["memory"] == before["memory"]
    for label in h.tables:
        if label.startswith("memory"):
            assert after[label][0] is not None and after[label][1] == ()
        else:
            assert after[label] == (None, None)


@pytest.mark.asyncio
async def test_missing_memory_source_fails_without_creating_business_tables(evidence_stores, tmp_path):
    h = evidence_stores
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(h.settings.database.postgres_memory_table)))
    before = physical_evidence(h)
    result = await initialize_cli(h, tmp_path, "missing-source", execute=True)
    assert result.returncode == 1
    assert result.stdout == b""
    assert b"framework_evidence_initialization_failed" in result.stderr
    assert b"error_type" in result.stderr and b"Traceback" not in result.stderr
    assert physical_evidence(h) == before
