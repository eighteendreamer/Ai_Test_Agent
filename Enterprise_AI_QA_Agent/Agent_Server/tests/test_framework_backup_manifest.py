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

    model_objects = ()
    artifact_refs = ()
    identities = {"session": ("session",), "task": ("task",), "attempt": ("attempt",),
        "tool_artifact": ()}
    if external:
        model = FrameworkModelObject(storage_uri="rustfs://qa-agent/model/request.json",
            sha256="a" * 64, size_bytes=1)
        model_objects = (FrameworkBackupObjectReference(binding_id="binding", attempt_id="attempt",
            origin="call_request", reference=model),)
        artifact = FrameworkBackupArtifactReference(artifact_id="artifact", path="rustfs://qa-agent/report.json",
            storage_mode="path_only", database_content_available=False)
        artifact_refs = (artifact,)
        identities["tool_artifact"] = (artifact.artifact_id,)
    return FrameworkBackupClosure(
        binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint",
        checkpoint_ids=("checkpoint",), delta_checkpoint_ids=("checkpoint",),
        application_identities=identities, model_evidence_objects=model_objects,
        tool_artifact_references=artifact_refs,
    )


def _reference_models():
    from src.runtime.framework_mysql_backup import MySQLBackupReference
    from src.runtime.framework_object_backup import ObjectBackupReference
    from src.runtime.framework_postgres_backup import PostgresBackupReference
    from src.runtime.framework_redis_backup import RedisBackupReference

    return {
        "postgres": PostgresBackupReference(archive_sha256="1" * 64, size_bytes=10,
            source_database="qa", server_version="PostgreSQL 18", snapshot_id="snapshot"),
        "mysql": MySQLBackupReference(archive_sha256="2" * 64, size_bytes=11,
            source_database="qa", server_version="MySQL 8.0", tables=("model_config",)),
        "redis": RedisBackupReference(archive_sha256="3" * 64, size_bytes=12, key_count=1),
        "object": ObjectBackupReference(archive_sha256="4" * 64, size_bytes=13, object_count=2),
    }


def test_manifest_binds_all_store_references_and_external_object_count():
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    refs = _reference_models()
    closure = _closure(external=True)
    closure_sha256 = hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest()
    manifest = FrameworkBackupManifest(
        manifest_id="backup-1", captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
        closure=closure, closure_file="closure.json", closure_sha256=closure_sha256,
        postgres_file="postgres.dump", mysql_file="mysql.sql", redis_file="redis.zip",
        object_archive=refs["object"], object_archive_file="objects.zip",
    )
    assert manifest.external_object_count == 2
    assert manifest.object_archive.object_count == manifest.external_object_count


def test_manifest_rejects_missing_object_archive_for_external_closure():
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    refs = _reference_models()
    closure = _closure(external=True)
    with pytest.raises(ValueError, match="object archive"):
        FrameworkBackupManifest(
            manifest_id="backup-1", captured_at=datetime.now(timezone.utc),
            postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
            closure=closure, closure_file="closure.json", postgres_file="postgres.dump",
            mysql_file="mysql.sql", redis_file="redis.zip",
            closure_sha256=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest(),
        )


def test_manifest_rejects_incomplete_object_count_and_unsafe_paths():
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    refs = _reference_models()
    closure = _closure(external=True)
    with pytest.raises(ValueError, match="object count"):
        FrameworkBackupManifest(
            manifest_id="backup-1", captured_at=datetime.now(timezone.utc),
            postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
            closure=closure, closure_file="closure.json", postgres_file="postgres.dump",
            mysql_file="mysql.sql", redis_file="redis.zip",
            closure_sha256=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest(),
            object_archive=refs["object"].model_copy(update={"object_count": 1}),
            object_archive_file="objects.zip",
        )
    with pytest.raises(ValueError, match="relative"):
        inline = _closure(external=False)
        FrameworkBackupManifest(
            manifest_id="backup-1", captured_at=datetime.now(timezone.utc),
            postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
            closure=inline, closure_file="../closure.json", postgres_file="postgres.dump",
            mysql_file="mysql.sql", redis_file="redis.zip",
            closure_sha256=hashlib.sha256(inline.model_dump_json(indent=2).encode()).hexdigest(),
        )


def test_manifest_rejects_closure_digest_that_does_not_match_serialized_closure():
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    refs = _reference_models()
    closure = _closure(external=False)
    with pytest.raises(ValueError, match="closure SHA-256"):
        FrameworkBackupManifest(
            manifest_id="backup-1", captured_at=datetime.now(timezone.utc),
            postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
            closure=closure, closure_file="closure.json", closure_sha256="f" * 64,
            postgres_file="postgres.dump", mysql_file="mysql.sql", redis_file="redis.zip",
        )


def test_manifest_writes_exclusive_integrity_checked_json(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest

    refs = _reference_models()
    closure = _closure(external=False)
    manifest = FrameworkBackupManifest(
        manifest_id="backup-1", captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
        closure=closure, closure_file="closure.json",
        closure_sha256=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest(),
        postgres_file="postgres.dump", mysql_file="mysql.sql", redis_file="redis.zip",
    )
    destination = tmp_path / "manifest.json"
    digest = write_backup_manifest(destination, manifest)
    original = destination.read_bytes()
    assert digest == hashlib.sha256(original).hexdigest()
    with pytest.raises(FileExistsError):
        write_backup_manifest(destination, manifest)
    assert destination.read_bytes() == original


def test_verify_backup_manifest_checks_all_declared_archive_files(tmp_path):
    from src.runtime.framework_backup_manifest import (
        FrameworkBackupManifest, verify_backup_manifest, write_backup_manifest,
    )

    refs = _reference_models()
    closure = _closure(external=False)
    closure_bytes = closure.model_dump_json(indent=2).encode("utf-8")
    files = {
        "closure.json": closure_bytes,
        "postgres.dump": b"postgres-archive",
        "mysql.sql": b"mysql-archive",
        "redis.zip": b"redis-archive",
    }
    for name, content in files.items():
        (tmp_path / name).write_bytes(content)
    refs["postgres"] = refs["postgres"].model_copy(update={"archive_sha256": hashlib.sha256(files["postgres.dump"]).hexdigest(),
        "size_bytes": len(files["postgres.dump"])})
    refs["mysql"] = refs["mysql"].model_copy(update={"archive_sha256": hashlib.sha256(files["mysql.sql"]).hexdigest(),
        "size_bytes": len(files["mysql.sql"])})
    refs["redis"] = refs["redis"].model_copy(update={"archive_sha256": hashlib.sha256(files["redis.zip"]).hexdigest(),
        "size_bytes": len(files["redis.zip"])})
    manifest = FrameworkBackupManifest(
        manifest_id="backup-verify", captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
        closure=closure, closure_file="closure.json",
        closure_sha256=hashlib.sha256(closure_bytes).hexdigest(),
        postgres_file="postgres.dump", mysql_file="mysql.sql", redis_file="redis.zip",
    )
    manifest_path = tmp_path / "manifest.json"
    write_backup_manifest(manifest_path, manifest)
    assert verify_backup_manifest(manifest_path) == manifest

    (tmp_path / "mysql.sql").write_bytes(b"changed")
    with pytest.raises(ValueError, match="MySQL archive"):
        verify_backup_manifest(manifest_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", ["model_uri", "artifact_uri", "model_bytes", "member_bytes", "none"])
async def test_verify_manifest_matches_actual_object_inventory_to_closure(tmp_path, mismatch):
    from src.runtime.framework_backup_manifest import (
        FrameworkBackupManifest, verify_backup_manifest, write_backup_manifest,
    )
    from src.runtime.framework_object_backup import backup_framework_objects
    from src.schemas.framework_model_call import FrameworkModelObject

    closure = _closure(external=True)
    model_uri = closure.model_evidence_objects[0].reference.storage_uri
    artifact_uri = closure.tool_artifact_references[0].path
    model_bytes, artifact_bytes = b"frozen model response", b"tool evidence"
    model = FrameworkModelObject(storage_uri=model_uri,
        sha256=hashlib.sha256(model_bytes).hexdigest(), size_bytes=len(model_bytes))
    closure = closure.model_copy(update={"model_evidence_objects": (
        closure.model_evidence_objects[0].model_copy(update={"reference": model}),)})
    objects = {
        model_uri if mismatch != "model_uri" else "rustfs://qa-agent/unrelated/model.json": (
            model_bytes if mismatch != "model_bytes" else b"different frozen response"),
        artifact_uri if mismatch != "artifact_uri" else "rustfs://qa-agent/unrelated/report.json": artifact_bytes,
    }

    class Storage:
        async def read_object_uri(self, uri):
            return {"content": objects[uri], "content_type": "application/json"}

    archive = tmp_path / "objects.zip"
    reference = await backup_framework_objects(Storage(), [FrameworkModelObject(storage_uri=uri,
        sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))
        for uri, content in objects.items()], archive)
    if mismatch == "member_bytes":
        import zipfile

        with zipfile.ZipFile(archive) as zipped:
            members = {name: zipped.read(name) for name in zipped.namelist()}
        members["objects/" + model.sha256] = b"changed member"
        with zipfile.ZipFile(archive, "w") as zipped:
            for name, content in members.items():
                zipped.writestr(name, content)
        raw = archive.read_bytes()
        reference = reference.model_copy(update={"archive_sha256": hashlib.sha256(raw).hexdigest(),
            "size_bytes": len(raw)})
    refs = _reference_models()
    for name, key in (("postgres.dump", "postgres"), ("mysql.sql", "mysql"), ("redis.zip", "redis")):
        content = key.encode()
        (tmp_path / name).write_bytes(content)
        refs[key] = refs[key].model_copy(update={"archive_sha256": hashlib.sha256(content).hexdigest(),
            "size_bytes": len(content)})
    closure_bytes = closure.model_dump_json(indent=2).encode()
    (tmp_path / "closure.json").write_bytes(closure_bytes)
    manifest = FrameworkBackupManifest(manifest_id="exact-objects", captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
        closure=closure, closure_file="closure.json", closure_sha256=hashlib.sha256(closure_bytes).hexdigest(),
        object_archive=reference, object_archive_file="objects.zip")
    path = tmp_path / "manifest.json"
    write_backup_manifest(path, manifest)
    original_files = {item.name: item.read_bytes() for item in tmp_path.iterdir()}
    if mismatch == "none":
        assert verify_backup_manifest(path) == manifest
    else:
        reason = ("Archived object differs from its declared reference" if mismatch == "member_bytes"
            else "Object archive model bytes differ from closure reference" if mismatch == "model_bytes"
            else "Object archive URI inventory differs from closure")
        with pytest.raises(ValueError, match=reason):
            verify_backup_manifest(path)
    assert {item.name: item.read_bytes() for item in tmp_path.iterdir()} == original_files
