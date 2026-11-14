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
            closure=closure, closure_file="closure.json",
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
            closure=closure, closure_file="closure.json",
            closure_sha256=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest(),
            object_archive=refs["object"].model_copy(update={"object_count": 1}),
            object_archive_file="objects.zip",
        )
    with pytest.raises(ValueError, match="relative"):
        inline = _closure(external=False)
        FrameworkBackupManifest(
            manifest_id="backup-1", captured_at=datetime.now(timezone.utc),
            postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
            closure=inline, closure_file="../closure.json",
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
    )
    destination = tmp_path / "manifest.json"
    digest = write_backup_manifest(destination, manifest)
    original = destination.read_bytes()
    assert digest == hashlib.sha256(original).hexdigest()
    with pytest.raises(FileExistsError):
        write_backup_manifest(destination, manifest)
    assert destination.read_bytes() == original
