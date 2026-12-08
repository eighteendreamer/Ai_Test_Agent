from __future__ import annotations

from datetime import datetime, timezone
import hashlib

import pytest


def _closure(*, external: bool):
    from src.runtime.framework_consistent_backup import (
        FrameworkBackupArtifactReference,
        FrameworkBackupClosure,
        FrameworkBackupObjectReference,
    )
    from src.schemas.framework_model_call import FrameworkModelObject

    identities = {
        "session": ("session",),
        "task": ("task",),
        "attempt": ("attempt",),
        "tool_artifact": (),
    }
    model_objects = ()
    artifact_refs = ()
    if external:
        model = FrameworkModelObject(
            storage_uri="rustfs://qa-agent/model/request.json",
            sha256=hashlib.sha256(b"model").hexdigest(),
            size_bytes=len(b"model"),
        )
        model_objects = (
            FrameworkBackupObjectReference(
                binding_id="binding",
                attempt_id="attempt",
                origin="call_request",
                reference=model,
            ),
        )
        artifact = FrameworkBackupArtifactReference(
            artifact_id="artifact",
            path="rustfs://qa-agent/report.json",
            storage_mode="path_only",
            database_content_available=False,
        )
        artifact_refs = (artifact,)
        identities["tool_artifact"] = (artifact.artifact_id,)
    return FrameworkBackupClosure(
        binding_fingerprint="b" * 64,
        session_id="session",
        thread_id="thread",
        checkpoint_schema="backup_test",
        latest_checkpoint_id="checkpoint",
        checkpoint_ids=("checkpoint",),
        delta_checkpoint_ids=("checkpoint",),
        application_identities=identities,
        model_evidence_objects=model_objects,
        tool_artifact_references=artifact_refs,
    )


def _references():
    from src.runtime.framework_mysql_backup import MySQLBackupReference
    from src.runtime.framework_object_backup import ObjectBackupReference
    from src.runtime.framework_postgres_backup import PostgresBackupReference
    from src.runtime.framework_redis_backup import RedisBackupReference

    return {
        "postgres": PostgresBackupReference(
            archive_sha256="1" * 64,
            size_bytes=1,
            source_database="qa",
            server_version="PostgreSQL 18",
            snapshot_id="snapshot",
        ),
        "mysql": MySQLBackupReference(
            archive_sha256="2" * 64,
            size_bytes=1,
            source_database="qa",
            server_version="MySQL 8.0",
            tables=("model_config",),
        ),
        "redis": RedisBackupReference(archive_sha256="3" * 64, size_bytes=1, key_count=1),
        "object": ObjectBackupReference(archive_sha256="4" * 64, size_bytes=1, object_count=2),
    }


async def _manifest_files(tmp_path, *, external: bool, runner: bool = False, local: bool = False):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest

    closure = _closure(external=external)
    closure_bytes = closure.model_dump_json(indent=2).encode("utf-8")
    files = {
        "closure.json": closure_bytes,
        "postgres.dump": b"p",
        "mysql.sql": b"m",
        "redis.zip": b"r",
    }
    refs = _references()
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
    refs["postgres"] = refs["postgres"].model_copy(update={
        "archive_sha256": hashlib.sha256(files["postgres.dump"]).hexdigest(),
        "size_bytes": len(files["postgres.dump"]),
    })
    refs["mysql"] = refs["mysql"].model_copy(update={
        "archive_sha256": hashlib.sha256(files["mysql.sql"]).hexdigest(),
        "size_bytes": len(files["mysql.sql"]),
    })
    refs["redis"] = refs["redis"].model_copy(update={
        "archive_sha256": hashlib.sha256(files["redis.zip"]).hexdigest(),
        "size_bytes": len(files["redis.zip"]),
    })
    object_archive = None
    object_archive_file = None
    if external:
        from src.runtime.framework_object_backup import backup_framework_objects
        from src.schemas.framework_model_call import FrameworkModelObject

        objects = {closure.model_evidence_objects[0].reference.storage_uri: b"model",
            closure.tool_artifact_references[0].path: b"artifact"}

        class Storage:
            async def read_object_uri(self, uri):
                return {"content": objects[uri], "content_type": "application/json"}

        object_archive = await backup_framework_objects(Storage(), [FrameworkModelObject(storage_uri=uri,
            sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))
            for uri, content in objects.items()], tmp_path / "objects.zip")
        object_archive_file = "objects.zip"
    runner_archive = None
    runner_archive_file = None
    if runner:
        from src.application.compatibility.runner_journal import RunnerJournal
        from src.runtime.framework_runner_backup import backup_runner_files

        state = tmp_path / "runner_state.json"
        state.write_bytes(b"runner-state")
        journal_path = tmp_path / "runner.sqlite3"
        journal = RunnerJournal(journal_path, base_url="http://test", runner_id="runner")
        try:
            journal._db.execute("PRAGMA journal_mode=WAL")
            journal._db.execute("PRAGMA wal_autocheckpoint=0")
            journal.enqueue([{"task_id": "task", "metadata": {"assignment_id": "assignment"}}])
            journal.update("assignment", "executing")
            runner_archive = await backup_runner_files(
                (("server_state", state), ("runner_journal", journal_path)), tmp_path / "runner.zip"
            )
        finally:
            journal.close()
        runner_archive_file = "runner.zip"
    local_file_archive = None
    local_file_archive_file = None
    if local:
        from src.runtime.framework_database_backup_inventory import FrameworkLocalFileReference
        from src.runtime.framework_local_file_backup import backup_local_files

        local_source = tmp_path / "artifact.txt"
        local_source.write_bytes(b"local-artifact")
        local_content = local_source.read_bytes()
        local_ref = FrameworkLocalFileReference(artifact_id="artifact", path=str(local_source), status="present",
            sha256=hashlib.sha256(local_content).hexdigest(), size_bytes=len(local_content))
        local_file_archive = await backup_local_files((local_ref,), tmp_path / "local.zip")
        local_file_archive_file = "local.zip"
    manifest = FrameworkBackupManifest(
        manifest_id="restore-manifest",
        captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"],
        mysql=refs["mysql"],
        redis=refs["redis"],
        closure=closure,
        closure_file="closure.json",
        closure_sha256=hashlib.sha256(closure_bytes).hexdigest(),
        object_archive=object_archive,
        object_archive_file=object_archive_file,
        runner_archive=runner_archive,
        runner_archive_file=runner_archive_file,
        local_file_archive=local_file_archive,
        local_file_archive_file=local_file_archive_file,
    )
    path = tmp_path / "manifest.json"
    write_backup_manifest(path, manifest)
    return path, manifest


@pytest.mark.asyncio
async def test_restore_manifest_verifies_then_restores_all_stores_in_order(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore

    manifest_path, manifest = await _manifest_files(tmp_path, external=True)
    calls = []

    def postgres(*args, **kwargs):
        calls.append("postgres")

    def mysql(*args, **kwargs):
        calls.append("mysql")

    async def redis(*args, **kwargs):
        calls.append("redis")
        return {"created": 1, "expired": 0, "absent": 0}

    async def objects(*args, **kwargs):
        calls.append("objects")
        return {"created": 2, "existing": 0}

    async def redis_preflight(*args, **kwargs):
        calls.append("preflight-redis")

    async def objects_preflight(*args, **kwargs):
        calls.append("preflight-objects")

    def postgres_preflight(*args, **kwargs):
        calls.append("preflight-postgres")

    def mysql_preflight(*args, **kwargs):
        calls.append("preflight-mysql")

    monkeypatch.setattr(restore, "restore_postgres_database", postgres)
    monkeypatch.setattr(restore, "restore_mysql_tables", mysql)
    monkeypatch.setattr(restore, "restore_redis_keys", redis)
    monkeypatch.setattr(restore, "restore_framework_objects", objects)
    monkeypatch.setattr(restore, "validate_postgres_restore_target", postgres_preflight)
    monkeypatch.setattr(restore, "validate_mysql_restore_target", mysql_preflight)
    monkeypatch.setattr(restore, "validate_redis_restore_target", redis_preflight)
    monkeypatch.setattr(restore, "validate_framework_object_restore_target", objects_preflight)

    result = await restore.restore_backup_manifest(
        object(),
        manifest_path,
        redis_client=object(),
        object_storage=object(),
        mysql_client_options="private.cnf",
    )

    assert calls == [
        "preflight-postgres", "preflight-mysql", "preflight-redis", "preflight-objects",
        "postgres", "mysql", "redis", "objects",
    ]
    assert result["manifest_id"] == manifest.manifest_id
    assert result["stages"]["redis"] == {"created": 1, "expired": 0, "absent": 0}
    assert result["stages"]["objects"] == {"created": 2, "existing": 0}


@pytest.mark.asyncio
async def test_restore_manifest_require_quiescence_rejects_legacy_before_target_access(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore

    manifest_path, _ = await _manifest_files(tmp_path, external=False)
    monkeypatch.setattr(restore, "validate_postgres_restore_target",
        lambda *args, **kwargs: pytest.fail("quiescence gate must run before target access"))
    with pytest.raises(ValueError, match="quiescence"):
        await restore.restore_backup_manifest(
            object(), manifest_path, redis_client=object(), mysql_client_options="private.cnf",
            require_quiescence=True,
        )


@pytest.mark.asyncio
async def test_restore_manifest_require_quiescence_allows_verified_v3(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore
    from src.runtime.framework_backup_manifest import (
        FrameworkBackupManifest, FrameworkBackupQuiescenceEvidence, write_backup_manifest,
    )

    legacy_path, legacy = await _manifest_files(tmp_path, external=False)
    evidence_path = tmp_path / "quiescence.json"
    evidence_path.write_text(FrameworkBackupQuiescenceEvidence(
        evidence_id="restore-probe", observed_at=datetime.now(timezone.utc),
        components=("postgres", "mysql", "redis"), method="deployment_probe",
    ).model_dump_json(indent=2), encoding="utf-8")
    v3 = FrameworkBackupManifest.model_validate({**legacy.model_dump(),
        "schema_version": 3, "quiescence_evidence_file": evidence_path.name,
        "quiescence_evidence_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest()})
    manifest_path = tmp_path / "v3-manifest.json"
    write_backup_manifest(manifest_path, v3)
    assert legacy_path.exists()
    monkeypatch.setattr(restore, "validate_postgres_restore_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "validate_mysql_restore_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "restore_postgres_database", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "restore_mysql_tables", lambda *args, **kwargs: None)
    async def validate_redis(*args, **kwargs):
        return None
    monkeypatch.setattr(restore, "validate_redis_restore_target", validate_redis)
    monkeypatch.setattr(restore, "restore_redis_keys", lambda *args, **kwargs: _empty_restore())
    result = await restore.restore_backup_manifest(
        object(), manifest_path, redis_client=object(), mysql_client_options="private.cnf",
        require_quiescence=True,
    )
    assert result["manifest_id"] == v3.manifest_id


@pytest.mark.asyncio
async def test_restore_manifest_requires_complete_retention_before_target_access(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore

    manifest_path, _ = await _manifest_files(tmp_path, external=False)
    monkeypatch.setattr(restore, "validate_postgres_restore_target",
        lambda *args, **kwargs: pytest.fail("retention gate must run before target access"))
    with pytest.raises(ValueError, match="retention"):
        await restore.restore_backup_manifest(
            object(), manifest_path, redis_client=object(), mysql_client_options="private.cnf",
            require_retention_complete=True,
        )


async def _empty_restore():
    return {"created": 0, "expired": 0, "absent": 0}


@pytest.mark.asyncio
async def test_restore_manifest_restores_runner_files_after_all_preflights(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore

    manifest_path, manifest = await _manifest_files(tmp_path, external=False, runner=True)
    target = tmp_path / "runner-target"
    target.mkdir()
    calls = []

    monkeypatch.setattr(restore, "validate_postgres_restore_target", lambda *args, **kwargs: calls.append("preflight-postgres"))
    monkeypatch.setattr(restore, "validate_mysql_restore_target", lambda *args, **kwargs: calls.append("preflight-mysql"))

    async def valid_redis(*args, **kwargs):
        calls.append("preflight-redis")

    monkeypatch.setattr(restore, "validate_redis_restore_target", valid_redis)
    monkeypatch.setattr(restore, "restore_postgres_database", lambda *args, **kwargs: calls.append("postgres"))
    monkeypatch.setattr(restore, "restore_mysql_tables", lambda *args, **kwargs: calls.append("mysql"))

    async def restore_redis(*args, **kwargs):
        calls.append("redis")
        return {}

    monkeypatch.setattr(restore, "restore_redis_keys", restore_redis)
    result = await restore.restore_backup_manifest(
        object(), manifest_path, redis_client=object(), mysql_client_options="private.cnf",
        runner_destination_root=target,
    )
    assert calls == [
        "preflight-postgres", "preflight-mysql", "preflight-redis", "postgres", "mysql", "redis",
    ]
    assert result["stages"]["runner"]["created"] == 2
    assert (target / "server_state" / "runner_state.json").read_bytes() == b"runner-state"
    assert manifest.runner_archive is not None
    from src.application.compatibility.runner_journal import RunnerJournal

    restored = RunnerJournal(target / "runner_journal" / "runner.sqlite3",
        base_url="http://test", runner_id="runner")
    try:
        entry, = restored.entries()
        assert entry["assignment"] == "assignment" and entry["phase"] == "executing"
    finally:
        restored.close()


@pytest.mark.asyncio
async def test_restore_manifest_passes_runner_artifact_destinations_to_preflight_and_restore(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from src.runtime import framework_backup_restore as restore
    from src.runtime.framework_database_backup_inventory import FrameworkRunnerArtifactReference
    from src.runtime.framework_runner_backup import RunnerBackupReference

    files = {name: tmp_path / name for name in ("postgres.dump", "mysql.sql", "redis.zip", "runner.zip")}
    for path in files.values():
        path.write_bytes(b"archive")
    state = tmp_path / "source" / "runner_state.json"
    artifact_source = tmp_path / "source" / "evidence.log"
    target_root = tmp_path / "target"
    target_root.mkdir()
    target = target_root / "mapped" / artifact_source.name
    reference = FrameworkRunnerArtifactReference(source_kind="server_state", source_path=str(state),
        runner_id="runner", task_id="task", artifact_id="runner-mapped", uri=str(artifact_source),
        local_path=str(artifact_source), status="present", sha256="a" * 64, size_bytes=1)
    runner_reference = RunnerBackupReference(archive_sha256="b" * 64, size_bytes=7, file_count=1)
    refs = _references()
    manifest = SimpleNamespace(
        manifest_id="mapped-manifest", postgres_file="postgres.dump", mysql_file="mysql.sql", redis_file="redis.zip",
        runner_archive_file="runner.zip", object_archive=None, local_file_archive=None,
        runner_archive=runner_reference, postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
        database_inventory=SimpleNamespace(runner_artifact_references=(reference,), local_file_references=()),
    )
    monkeypatch.setattr(restore, "verify_backup_manifest_with_digest", lambda _path: (manifest, "c" * 64))
    for name in ("validate_postgres_restore_target", "validate_mysql_restore_target"):
        monkeypatch.setattr(restore, name, lambda *args, **kwargs: None)
    async def validate_redis(*args, **kwargs):
        return None
    monkeypatch.setattr(restore, "validate_redis_restore_target", validate_redis)
    monkeypatch.setattr(restore, "restore_postgres_database", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "restore_mysql_tables", lambda *args, **kwargs: None)
    async def restore_redis(*args, **kwargs):
        return {}
    monkeypatch.setattr(restore, "restore_redis_keys", restore_redis)
    captured = {}
    async def validate_runner(*args, **kwargs):
        captured["preflight"] = kwargs
    async def restore_runner(*args, **kwargs):
        captured["restore"] = kwargs
        return {"created": 1, "existing": 0}
    monkeypatch.setattr(restore, "validate_runner_restore_target", validate_runner)
    monkeypatch.setattr(restore, "restore_runner_files", restore_runner)

    result = await restore.restore_backup_manifest(
        object(), tmp_path / "manifest.json", redis_client=object(), mysql_client_options="private.cnf",
        runner_destination_root=target_root,
        runner_artifact_destinations={reference.artifact_id: target},
    )
    assert result["stages"]["runner"] == {"created": 1, "existing": 0}
    assert captured["preflight"]["artifact_destinations"] == {reference.artifact_id: target}
    assert captured["restore"]["artifact_destinations"] == {reference.artifact_id: target}


@pytest.mark.asyncio
async def test_restore_manifest_runner_conflict_is_preflight_only(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore

    manifest_path, _ = await _manifest_files(tmp_path, external=False, runner=True)
    target = tmp_path / "runner-target"
    (target / "server_state").mkdir(parents=True)
    (target / "server_state" / "runner_state.json").write_bytes(b"different")
    writes = []
    monkeypatch.setattr(restore, "validate_postgres_restore_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "validate_mysql_restore_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "restore_postgres_database", lambda *args, **kwargs: writes.append("postgres"))
    monkeypatch.setattr(restore, "restore_mysql_tables", lambda *args, **kwargs: writes.append("mysql"))

    async def valid_redis(*args, **kwargs):
        return None

    monkeypatch.setattr(restore, "validate_redis_restore_target", valid_redis)
    with pytest.raises(restore.BackupManifestRestoreError, match="preflight.runner"):
        await restore.restore_backup_manifest(
            object(), manifest_path, redis_client=object(), mysql_client_options="private.cnf",
            runner_destination_root=target,
        )
    assert writes == []


@pytest.mark.asyncio
async def test_restore_manifest_restores_local_files_after_preflight(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore

    manifest_path, _ = await _manifest_files(tmp_path, external=False, local=True)
    target = tmp_path / "local-target"
    target.mkdir()
    monkeypatch.setattr(restore, "validate_postgres_restore_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "validate_mysql_restore_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "restore_postgres_database", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "restore_mysql_tables", lambda *args, **kwargs: None)

    async def valid_redis(*args, **kwargs):
        return {}

    async def restore_redis(*args, **kwargs):
        return {}

    monkeypatch.setattr(restore, "validate_redis_restore_target", valid_redis)
    monkeypatch.setattr(restore, "restore_redis_keys", restore_redis)
    result = await restore.restore_backup_manifest(
        object(), manifest_path, redis_client=object(), mysql_client_options="private.cnf",
        local_file_destination_root=target,
    )
    assert result["stages"]["local_files"] == {"created": 1, "existing": 0}
    assert (target / "artifact" / "artifact.txt").read_bytes() == b"local-artifact"


@pytest.mark.asyncio
async def test_restore_manifest_rejects_external_archive_without_object_storage(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore

    manifest_path, _ = await _manifest_files(tmp_path, external=True)
    monkeypatch.setattr(restore, "restore_postgres_database", lambda *args, **kwargs: pytest.fail("must not restore"))
    with pytest.raises(ValueError, match="object storage"):
        await restore.restore_backup_manifest(
            object(),
            manifest_path,
            redis_client=object(),
            mysql_client_options="private.cnf",
        )


@pytest.mark.asyncio
async def test_restore_manifest_reports_stage_and_does_not_continue_after_failure(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore

    manifest_path, _ = await _manifest_files(tmp_path, external=False)
    calls = []

    def postgres(*args, **kwargs):
        calls.append("postgres")

    def mysql(*args, **kwargs):
        calls.append("mysql")
        raise OSError("controlled restore failure")

    async def redis(*args, **kwargs):
        calls.append("redis")
        return {}

    monkeypatch.setattr(restore, "validate_postgres_restore_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "validate_mysql_restore_target", lambda *args, **kwargs: None)
    async def valid_redis(*args, **kwargs):
        return None

    monkeypatch.setattr(restore, "validate_redis_restore_target", valid_redis)

    monkeypatch.setattr(restore, "restore_postgres_database", postgres)
    monkeypatch.setattr(restore, "restore_mysql_tables", mysql)
    monkeypatch.setattr(restore, "restore_redis_keys", redis)

    with pytest.raises(restore.BackupManifestRestoreError) as caught:
        await restore.restore_backup_manifest(
            object(),
            manifest_path,
            redis_client=object(),
            mysql_client_options="private.cnf",
        )
    assert caught.value.stage == "mysql"
    assert isinstance(caught.value.__cause__, OSError)
    assert calls == ["postgres", "mysql"]


@pytest.mark.asyncio
async def test_restore_manifest_preflight_failure_prevents_all_target_writes(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore

    manifest_path, _ = await _manifest_files(tmp_path, external=False)
    writes = []
    monkeypatch.setattr(restore, "validate_postgres_restore_target", lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "validate_mysql_restore_target", lambda *args, **kwargs: None)

    async def fail_redis(*args, **kwargs):
        raise ValueError("occupied declared key")

    monkeypatch.setattr(restore, "validate_redis_restore_target", fail_redis)
    monkeypatch.setattr(restore, "restore_postgres_database", lambda *args, **kwargs: writes.append("postgres"))
    monkeypatch.setattr(restore, "restore_mysql_tables", lambda *args, **kwargs: writes.append("mysql"))
    monkeypatch.setattr(restore, "restore_redis_keys", lambda *args, **kwargs: writes.append("redis"))

    with pytest.raises(restore.BackupManifestRestoreError, match="preflight.redis"):
        await restore.restore_backup_manifest(
            object(),
            manifest_path,
            redis_client=object(),
            mysql_client_options="private.cnf",
        )
    assert writes == []


@pytest.mark.asyncio
async def test_restore_rejects_same_count_unrelated_objects_before_target_access(monkeypatch, tmp_path):
    from src.runtime import framework_backup_restore as restore
    from src.runtime.framework_backup_manifest import write_backup_manifest
    from src.runtime.framework_object_backup import backup_framework_objects
    from src.schemas.framework_model_call import FrameworkModelObject

    _, manifest = await _manifest_files(tmp_path, external=True)
    objects = {"rustfs://qa-agent/unrelated.json": b"unrelated",
        manifest.closure.tool_artifact_references[0].path: b"artifact"}

    class Storage:
        async def read_object_uri(self, uri):
            return {"content": objects[uri], "content_type": "application/json"}

    reference = await backup_framework_objects(Storage(), [FrameworkModelObject(storage_uri=uri,
        sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))
        for uri, content in objects.items()], tmp_path / "unrelated.zip")
    changed = manifest.model_copy(update={"object_archive": reference, "object_archive_file": "unrelated.zip"})
    path = tmp_path / "unrelated-manifest.json"
    write_backup_manifest(path, changed)

    def forbidden(*args, **kwargs):
        pytest.fail("A mismatched object archive must be rejected before accessing restore targets")

    monkeypatch.setattr(restore, "validate_postgres_restore_target", forbidden)
    monkeypatch.setattr(restore, "restore_postgres_database", forbidden)
    with pytest.raises(ValueError, match="Object archive URI inventory differs from closure"):
        await restore.restore_backup_manifest(object(), path, redis_client=object(),
            object_storage=object(), mysql_client_options="private.cnf")


@pytest.mark.asyncio
async def test_restore_rejects_incomplete_delta_closure_before_target_access(monkeypatch, tmp_path):
    import json

    from src.runtime import framework_backup_restore as restore
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure

    path, _ = await _manifest_files(tmp_path, external=False)
    payload = json.loads(path.read_text())
    payload["closure"]["delta_checkpoint_ids"] = []
    closure_bytes = FrameworkBackupClosure.model_validate(payload["closure"]).model_dump_json(indent=2).encode()
    (tmp_path / "closure.json").write_bytes(closure_bytes)
    payload["closure_sha256"] = hashlib.sha256(closure_bytes).hexdigest()
    path.write_text(json.dumps(payload), encoding="utf-8")
    before = {item.name: item.read_bytes() for item in tmp_path.iterdir()}

    def forbidden(*args, **kwargs):
        pytest.fail("An incomplete closure reached restore target I/O")

    monkeypatch.setattr(restore, "validate_postgres_restore_target", forbidden)
    monkeypatch.setattr(restore, "restore_postgres_database", forbidden)
    with pytest.raises(ValueError, match="Delta ancestor closure is incomplete"):
        await restore.restore_backup_manifest(object(), path, redis_client=object(),
            mysql_client_options="private.cnf")
    assert {item.name: item.read_bytes() for item in tmp_path.iterdir()} == before


@pytest.mark.asyncio
async def test_existing_remote_object_conflict_prevents_all_manifest_target_writes(monkeypatch, tmp_path, caplog):
    from src.runtime import framework_backup_restore as restore

    path, _ = await _manifest_files(tmp_path, external=True)
    writes = []

    class Storage:
        async def read_object_uri_if_exists(self, uri):
            return {"content": b"existing conflicting bytes", "content_type": "application/json"}

        async def restore_object_uri_if_absent(self, uri, **kwargs):
            writes.append("objects")
            return False

        async def read_object_uri(self, uri):
            return await self.read_object_uri_if_exists(uri)

    monkeypatch.setattr(restore, "validate_postgres_restore_target", lambda *args: None)
    monkeypatch.setattr(restore, "validate_mysql_restore_target", lambda *args: None)

    async def valid_redis(*args):
        return None

    monkeypatch.setattr(restore, "validate_redis_restore_target", valid_redis)
    monkeypatch.setattr(restore, "restore_postgres_database", lambda *args, **kwargs: writes.append("postgres"))
    monkeypatch.setattr(restore, "restore_mysql_tables", lambda *args, **kwargs: writes.append("mysql"))

    async def redis_write(*args):
        writes.append("redis")
        return {}

    monkeypatch.setattr(restore, "restore_redis_keys", redis_write)
    with pytest.raises(restore.BackupManifestRestoreError) as caught:
        await restore.restore_backup_manifest(object(), path, redis_client=object(), object_storage=Storage(),
            mysql_client_options="private.cnf")
    assert writes == [], "A known remote object conflict was discovered after earlier target writes"
    assert caught.value.stage == "preflight.objects"
    from src.core.log_format import ContextFormatter

    record, = [item for item in caplog.records if item.message == "framework_backup_manifest_restore_failed"]
    assert record.completed_stage_count == 0
    assert '"recovery_phase":"preflight.objects"' in ContextFormatter('%(message)s').format(record)
