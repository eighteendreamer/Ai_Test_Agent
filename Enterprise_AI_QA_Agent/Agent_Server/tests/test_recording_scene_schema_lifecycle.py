"""Prepared scene tables preserve captured versions and original lineage rules."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.recorder.scene_service import RecordingSceneService
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.recording_scene_store import PostgresRecordingSceneStore, scene_hash
from src.schemas.recording_scene import SceneBundle, SceneVersionRequest
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def scene_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin, runtime = p.h.settings.model_copy(deep=True), p.settings.model_copy(deep=True)
    suffix = uuid4().hex[:16]
    for settings in (admin, runtime):
        settings.database.postgres_recording_scene_table = "scene_schema_" + suffix
        settings.database.postgres_recording_scene_version_table = "scene_version_schema_" + suffix
    original, store = PostgresRecordingSceneStore(admin), PostgresRecordingSceneStore(runtime)
    runtime.database.postgres_preinitialized_components = ["recording_scenes"]
    await original.initialize()
    source = Path(__file__).resolve().parents[2] / "docs/upgrade_2026-10-03/p5-recording-scene-product-first"
    first = SceneBundle.model_validate_json(json.loads((source / "scene-create-http.json").read_text(encoding="utf-8"))["payload"])
    second = SceneBundle.model_validate_json((source / "version2.json").read_text(encoding="utf-8"))
    assert first.version.version == 1 and second.version.version == 2 and second.version.parent_version_id == first.version.id
    assert first.scene_id == second.scene_id and first.project_id == second.project_id
    for bundle in (first, second):
        value = bundle.version
        assert scene_hash({"content": value.content.model_dump(mode="json"), "source": value.source}) == value.content_hash
        assert scene_hash(value.source["original_draft"]) == value.source["original_hash"]
    try:
        assert (await original.save(first.version, create=True)).version == first.version
        assert (await original.save(second.version)).version == second.version
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in (original._heads, original._versions):
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(sql.Identifier(table), sql.Identifier(p.role)))
        async def project(project_id):
            assert project_id == first.project_id
        service = RecordingSceneService(store=store, recorder_service=None,
            project_service=SimpleNamespace(get=project, require_active=project), case_service=None)
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, original=original, store=store,
            first=first, second=second, service=service, tables=[original._versions, original._heads])
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in (original._versions, original._heads):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_scenes(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    result = {}
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in p.tables:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


@pytest.mark.asyncio
async def test_scene_readiness_keeps_original_v1_v2_full_payloads_hashes_and_lineage(scene_login):
    p = scene_login
    before = physical_scenes(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_versions", (p.original._versions,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_scenes(p) == before
    project, scene = p.first.project_id, p.first.scene_id
    assert (await p.store.get(project, scene)).version == p.second.version
    assert (await p.store.get(project, scene, p.first.version.id)).version == p.first.version
    recovered = await p.store.by_request(project, p.first.version.request_id)
    assert recovered.version == p.first.version and recovered.current_version_id == p.second.version.id
    assert (await p.store.version_by_request(project, scene, p.second.version.request_id)).version == p.second.version
    assert await p.store.version_by_request(project, scene, "missing-request") is None
    assert await p.store.by_request(str(uuid4()), p.first.version.request_id) is None
    assert [item["version"] for item in await p.store.versions(project, scene)] == [2, 1]
    listed = await p.store.list(project, 1, 0)
    assert len(listed["items"]) == 1 and listed["items"][0]["current_version_id"] == p.second.version.id and not listed["has_more"]
    searched = await p.store.search(project, p.second.version.content.name, 1, 0)
    assert searched["items"][0]["content_hash"] == p.second.version.content_hash
    with pytest.raises(KeyError, match="project"):
        await p.store.get(str(uuid4()), scene)
    with pytest.raises(KeyError, match="version"):
        await p.store.get(project, scene, "missing-version")
    assert physical_scenes(p) == before


@pytest.mark.asyncio
async def test_scene_runtime_original_request_identity_and_parent_race_keep_old_versions(scene_login):
    p = scene_login
    await p.store.initialize()
    before = physical_scenes(p)
    assert (await p.store.save(p.first.version, create=True)).version == p.first.version
    assert (await p.store.save(p.second.version)).version == p.second.version
    with pytest.raises(ValueError, match="identity reused"):
        await p.store.save(p.second.version.model_copy(update={"request_hash": "different-content"}))
    assert physical_scenes(p) == before
    edits = [SceneVersionRequest(request_id=str(uuid4()), parent_version_id=p.second.version.id,
        change_reason="Schema concurrency fixture", content=p.second.version.content.model_copy(deep=True, update={"name": title}))
        for title in ("Scene schema A", "Scene schema B")]
    results = await asyncio.gather(*(p.service.update(p.first.project_id, p.first.scene_id, edit) for edit in edits), return_exceptions=True)
    assert sum(isinstance(value, ValueError) and "newer version" in str(value) for value in results) == 1
    winners = [value for value in results if isinstance(value, SceneBundle)]
    assert len(winners) == 1 and winners[0].version.version == 3
    current = await p.store.get(p.first.project_id, p.first.scene_id)
    assert current.version == winners[0].version and current.version.parent_version_id == p.second.version.id
    assert (await p.store.get(p.first.project_id, p.first.scene_id, p.first.version.id)).version == p.first.version
    assert (await p.store.get(p.first.project_id, p.first.scene_id, p.second.version.id)).version == p.second.version
    assert [row["version"] for row in await p.store.versions(p.first.project_id, p.first.scene_id)] == [3, 2, 1]


@pytest.mark.asyncio
async def test_scene_runtime_original_hash_failure_rolls_back_head_and_version_together(scene_login):
    p = scene_login
    await p.store.initialize()
    before = physical_scenes(p)
    version = p.service._version(p.first.project_id, str(uuid4()), 1, None, str(uuid4()), "fixture-request",
        p.first.version.content, p.first.version.source)
    invalid = version.model_copy(update={"content_hash": "wrong-content-hash"})
    with pytest.raises(ValueError, match="hash mismatch"):
        await p.store.save(invalid, create=True)
    assert await p.store.by_request(version.project_id, version.request_id) is None
    assert physical_scenes(p) == before
    assert (await p.store.save(version, create=True)).version == version


@pytest.mark.asyncio
async def test_scene_runtime_original_archive_filter_keeps_readable_historical_versions(scene_login):
    p = scene_login
    await p.store.initialize()
    edit = SceneVersionRequest(request_id=str(uuid4()), parent_version_id=p.second.version.id,
        change_reason="Explicit fixture archive", content=p.second.version.content.model_copy(deep=True, update={"status": "archived"}))
    archived = await p.service.update(p.first.project_id, p.first.scene_id, edit)
    assert archived.version.version == 3
    assert (await p.store.search(p.first.project_id, "", 10, 0))["items"] == []
    assert len((await p.store.list(p.first.project_id, 10, 0))["items"]) == 1
    assert (await p.store.get(p.first.project_id, p.first.scene_id, p.second.version.id)).version == p.second.version


DAMAGE = [("_heads", name) for name in ("missing", "current_version_id", "request_hash", "primary", "request_key", "deferred")] + [
    ("_versions", name) for name in ("missing", "payload", "request_hash", "primary", "version_key", "request_key")]


@pytest.mark.asyncio
@pytest.mark.parametrize("attribute,damage", DAMAGE)
async def test_scene_schema_contract_is_checked_without_repair(scene_login, attribute, damage):
    p = scene_login
    table = getattr(p.original, attribute)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            if attribute == "_heads":
                # Remove only this fixture's version FK first; retain its table
                # and rows so the missing head contract is isolated.
                cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='f'", (p.original._versions,))
                foreign = cur.fetchone()["conname"]
                cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(p.original._versions), sql.Identifier(foreign)))
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"primary", "version_key", "request_key", "deferred"}:
            if damage == "primary":
                # Version FK references the head primary key.
                if attribute == "_heads":
                    cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='f'", (p.original._versions,))
                    foreign = cur.fetchone()["conname"]
                    cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(p.original._versions), sql.Identifier(foreign)))
                cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (table,))
            else:
                column = "version" if damage == "version_key" else "request_id"
                cur.execute("SELECT c.conname FROM pg_constraint c JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=ANY(c.conkey) "
                    "WHERE c.conrelid=to_regclass(%s) AND c.contype='u' AND a.attname=%s", (table, column))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE(project_id,request_id) DEFERRABLE INITIALLY IMMEDIATE").format(sql.Identifier(table)))
        else:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
    before = physical_scenes(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_scenes(p) == before


def test_recording_scenes_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["recording_scenes"])
    assert config.postgres_preinitialized_components == ["recording_scenes"]
