"""Prepared import catalogs preserve frozen previews and atomic case commits."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.test_cases.import_store import PostgresCaseImportStore
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.case_import import (
    CaseImportBatchRecord, CaseImportCandidate, CaseImportOptions, CaseImportPreview,
    CaseImportSettings, CaseImportSettingsRecord, CaseImportSourceRecord,
)
from src.schemas.case_management import TestCaseDraftCreateRequest as Draft
from tests.test_case_schema_lifecycle import (
    case_login, captured_draft, physical_cases,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def import_login(case_login):
    p = case_login
    suffix = uuid4().hex[:16]
    admin, runtime = p.admin_settings, p.settings
    admin.database.postgres_case_import_source_table = "import_source_" + suffix
    admin.database.postgres_case_import_batch_table = "import_batch_" + suffix
    for field in ("postgres_case_import_source_table", "postgres_case_import_batch_table"):
        setattr(runtime.database, field, getattr(admin.database, field))
    runtime.database.postgres_preinitialized_components = ["test_cases", "case_imports"]
    original = PostgresCaseImportStore(admin, p.original)
    await original.initialize()
    tables = [admin.database.postgres_case_import_batch_table, admin.database.postgres_case_import_source_table]
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("ALTER TABLE {} ADD COLUMN status TEXT NOT NULL DEFAULT 'active'").format(
                sql.Identifier(admin.database.postgres_project_table)))
            # Original commit_batch takes FOR SHARE on the active project row.
            cur.execute(sql.SQL("GRANT SELECT,UPDATE(status) ON {} TO {}").format(
                sql.Identifier(admin.database.postgres_project_table), sql.Identifier(p.p.role)))
            for table in tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.p.role)))
        yield SimpleNamespace(base=p, admin_settings=admin, settings=runtime, tables=tables,
            original=original, store=PostgresCaseImportStore(runtime, p.store))
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_import(p):
    result = physical_cases(p.base)
    schema = _postgres_schema(p.admin_settings)["tables"]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in p.tables:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                    sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


def frozen_import(p, *, key="retention"):
    case, version = captured_draft(p.base, key=key)
    fields = {"content_json", "execution_notes", "generation_metadata", "source_refs",
        "model_key", "prompt_version", "skill_versions"}
    draft = Draft(case_key=key, title=case.title, mode_key=case.mode_key, case_type=case.case_type,
        **version.model_dump(include=fields))
    content = json.dumps(version.content_json, ensure_ascii=False).encode()
    now = datetime.now(timezone.utc)
    source = CaseImportSourceRecord(id=str(uuid4()), project_id=case.project_id, filename="captured-retention.json",
        file_hash=hashlib.sha256(content).hexdigest(), size_bytes=len(content),
        storage_uri="fixture://retention-metadata-only", created_at=now)
    preview = CaseImportPreview(filename=source.filename, file_hash=source.file_hash,
        options=CaseImportOptions(layout="json", mode_key=case.mode_key),
        candidates=[CaseImportCandidate(row=1, draft=draft)])
    batch = CaseImportBatchRecord(id=str(uuid4()), project_id=case.project_id, source_id=source.id,
        preview_hash=hashlib.sha256(preview.model_dump_json().encode()).hexdigest(),
        config_snapshot=CaseImportSettingsRecord(scope_key="global", revision=1, payload=CaseImportSettings()),
        preview=preview, created_at=now)
    return source, batch, [(case, version)]


@pytest.mark.asyncio
async def test_import_readiness_preserves_committed_replay_and_atomic_runtime_drafts(import_login):
    p = import_login
    source, batch, entries = frozen_import(p)
    source = await p.original.save_source(source)
    batch = await p.original.save_batch(batch)
    committed = await p.original.commit_batch(source.project_id, batch.id, entries)
    _, pending, new_entries = frozen_import(p, key="retention-next")
    pending = pending.model_copy(update={"source_id": source.id})
    pending = await p.original.save_batch(pending)
    before = physical_import(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        for table in p.tables:
            cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
                "has_table_privilege(current_user,%s,'DELETE') AS delete_import", (table,))
            assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_import(p) == before
    assert await p.store.get_batch(source.project_id, batch.id) == committed
    assert await p.store.get_batch(source.project_id, pending.id) == pending
    assert await p.store.commit_batch(source.project_id, batch.id, []) == committed
    assert await p.store.save_source(source.model_copy(update={"id": str(uuid4())})) == source
    assert await p.store.save_batch(pending.model_copy(update={"id": str(uuid4())})) == pending
    assert physical_import(p) == before
    other = p.base.projects[1]
    assert await p.store.get_source(other, source.id) is None
    assert await p.store.get_batch(other, batch.id) is None
    result = await p.store.commit_batch(source.project_id, pending.id, new_entries)
    assert result.status == "committed" and result.case_ids == [new_entries[0][0].id]
    original_case = await p.base.store.get_case(entries[0][0].id)
    assert original_case.lifecycle_status == "draft" and original_case.active_version_id is None
    assert await p.base.store.get_version(entries[0][1].id) == entries[0][1]
    _, duplicate, duplicate_entries = frozen_import(p)
    duplicate = duplicate.model_copy(update={"source_id": source.id, "preview_hash": "d" * 64})
    duplicate = await p.store.save_batch(duplicate)
    before_conflict = physical_import(p)
    with pytest.raises(ValueError, match="未覆盖旧用例"):
        await p.store.commit_batch(source.project_id, duplicate.id, duplicate_entries)
    assert physical_import(p) == before_conflict
    assert (await p.store.get_batch(source.project_id, duplicate.id)).status == "previewed"
    await p.store.initialize()
    assert physical_import(p) == before_conflict


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    ("source", "missing"), ("batch", "missing"), ("source", "record"), ("batch", "record"),
    ("source", "id_key"), ("batch", "id_key"), ("source", "conflict_key"), ("batch", "conflict_key"),
    ("source", "deferred_key"), ("batch", "deferred_key"),
])
async def test_import_missing_schema_contract_is_not_repaired(import_login, relation, damage):
    p = import_login
    table = p.tables[1] if relation == "source" else p.tables[0]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            if relation == "source":
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.tables[0])))
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage == "record":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN record").format(sql.Identifier(table)))
        elif damage == "id_key":
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (table,))
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(table), sql.Identifier(cur.fetchone()["conname"])))
        else:
            columns = ["project_id", "file_hash"] if relation == "source" else ["source_id", "preview_hash"]
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) "
                "AND contype='u' AND pg_get_constraintdef(oid)=%s", (table, "UNIQUE (" + ", ".join(columns) + ")"))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
            if damage == "deferred_key":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE ({}) DEFERRABLE").format(
                    sql.Identifier(table), sql.SQL(",").join(sql.Identifier(column) for column in columns)))
    before = physical_import(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_import(p) == before


def test_import_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["case_imports"])
    assert config.postgres_preinitialized_components == ["case_imports"]
