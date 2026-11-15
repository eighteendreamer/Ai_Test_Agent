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


def _recorded_approval_closure():
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure

    # Minimized/anonymized from the real §360 formal approval manifest
    # SHA256 275187e39345b5b159154f99f46e7a3882c506d6220e07653cd9be257ab1c357.
    # Preserve its seven ancestors and three task/attempt identities. Unrelated
    # ledger objects, writes and events are omitted: none causes this failure.
    return FrameworkBackupClosure(
        binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint-6",
        latest_parent_checkpoint_id="checkpoint-5",
        checkpoint_ids=tuple(f"checkpoint-{index}" for index in range(7)),
        delta_checkpoint_ids=tuple(f"checkpoint-{index}" for index in range(7)),
        application_identities={"session": ("session",),
            "task": ("task-0", "task-1", "task-2"),
            "attempt": ("attempt-0", "attempt-1", "attempt-2")},
    )


@pytest.mark.parametrize("missing,reason", [
    ("parent", "checkpoint ancestor closure is incomplete"),
    ("delta", "Delta ancestor closure is incomplete"),
    ("task", "application identity closure is incomplete: task"),
    ("attempt", "application identity closure is incomplete: attempt"),
])
def test_manifest_rejects_incomplete_recorded_approval_closure_even_with_valid_digest(missing, reason):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    closure = _recorded_approval_closure()
    if missing == "parent":
        closure = closure.model_copy(update={
            "checkpoint_ids": tuple(item for item in closure.checkpoint_ids if item != closure.latest_parent_checkpoint_id),
            "delta_checkpoint_ids": tuple(item for item in closure.delta_checkpoint_ids if item != closure.latest_parent_checkpoint_id),
        })
    elif missing == "delta":
        closure = closure.model_copy(update={"delta_checkpoint_ids": tuple(
            item for item in closure.delta_checkpoint_ids if item != closure.latest_parent_checkpoint_id)})
    else:
        closure = closure.model_copy(update={"application_identities": {
            **closure.application_identities, missing: ()}})
    refs = _reference_models()
    with pytest.raises(ValueError, match=reason):
        FrameworkBackupManifest(manifest_id="incomplete-approval", captured_at=datetime.now(timezone.utc),
            postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
            closure=closure, closure_file="closure.json",
            closure_sha256=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest())


@pytest.mark.parametrize("version", [1, 2, 3, 4])
def test_manifest_still_accepts_complete_historical_closure_versions(version):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    closure = _recorded_approval_closure().model_copy(update={"schema_version": version})
    refs = _reference_models()
    manifest = FrameworkBackupManifest(manifest_id="complete-approval", captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
        closure=closure, closure_file="closure.json",
        closure_sha256=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest())
    assert manifest.closure == closure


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


def test_manifest_v3_requires_quiescence_evidence_for_deployment_audit():
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    refs = _reference_models()
    closure = _closure(external=False)
    with pytest.raises(ValueError, match="quiescence"):
        FrameworkBackupManifest(
            schema_version=3, manifest_id="deployment-audit", captured_at=datetime.now(timezone.utc),
            postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
            closure=closure, closure_file="closure.json",
            closure_sha256=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest(),
        )


def _write_minimal_manifest_for_audit(tmp_path, *, schema_version=1, evidence=None):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest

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
    fields = {}
    if evidence is not None:
        evidence_path = tmp_path / "quiescence.json"
        evidence_path.write_text(evidence.model_dump_json(indent=2), encoding="utf-8")
        fields = {"quiescence_evidence_file": evidence_path.name,
            "quiescence_evidence_sha256": hashlib.sha256(evidence_path.read_bytes()).hexdigest()}
    manifest = FrameworkBackupManifest(
        schema_version=schema_version, manifest_id="audit-manifest", captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"], closure=closure,
        closure_file="closure.json", closure_sha256=hashlib.sha256(closure_bytes).hexdigest(), **fields,
    )
    path = tmp_path / "manifest.json"
    write_backup_manifest(path, manifest)
    return path


def test_manifest_audit_reports_legacy_quiescence_gap_and_explicit_gate(tmp_path):
    from src.runtime.framework_backup_manifest import BackupManifestError, audit_backup_manifest

    path = _write_minimal_manifest_for_audit(tmp_path)
    audit = audit_backup_manifest(path)
    assert audit.quiescence_status == "unverified"
    assert audit.issues == ("producer_quiescence_unverified",)
    with pytest.raises(BackupManifestError, match="quiescence"):
        audit_backup_manifest(path, require_quiescence=True)


def test_manifest_v3_verifies_quiescence_sidecar_and_scope(tmp_path):
    from src.runtime.framework_backup_manifest import (
        FrameworkBackupQuiescenceEvidence, audit_backup_manifest, verify_backup_manifest,
    )

    evidence = FrameworkBackupQuiescenceEvidence(
        evidence_id="probe-1", observed_at=datetime.now(timezone.utc),
        components=("postgres", "mysql", "redis"), method="deployment_probe",
    )
    path = _write_minimal_manifest_for_audit(tmp_path, schema_version=3, evidence=evidence)
    assert verify_backup_manifest(path).schema_version == 3
    audit = audit_backup_manifest(path, require_quiescence=True)
    assert audit.quiescence_status == "attested" and audit.issues == ()


def test_manifest_v3_rejects_quiescence_scope_drift(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupQuiescenceEvidence, verify_backup_manifest

    evidence = FrameworkBackupQuiescenceEvidence(
        evidence_id="probe-2", observed_at=datetime.now(timezone.utc),
        components=("postgres", "mysql"), method="operator_attestation",
    )
    path = _write_minimal_manifest_for_audit(tmp_path, schema_version=3, evidence=evidence)
    with pytest.raises(ValueError, match="scope differs"):
        verify_backup_manifest(path)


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
async def test_verify_backup_manifest_checks_declared_runner_archive(tmp_path):
    from src.runtime.framework_backup_manifest import (
        FrameworkBackupManifest, verify_backup_manifest, write_backup_manifest,
    )
    from src.runtime.framework_runner_backup import backup_runner_files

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
    state = tmp_path / "runner_state.json"
    state.write_bytes(b"runner-state")
    runner_archive = tmp_path / "runner.zip"
    runner_reference = await backup_runner_files((("server_state", state),), runner_archive)
    refs = _reference_models()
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
    manifest = FrameworkBackupManifest(
        manifest_id="backup-runner-verify", captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
        closure=closure, closure_file="closure.json",
        closure_sha256=hashlib.sha256(closure_bytes).hexdigest(),
        runner_archive=runner_reference, runner_archive_file="runner.zip",
    )
    manifest_path = tmp_path / "manifest.json"
    write_backup_manifest(manifest_path, manifest)
    assert verify_backup_manifest(manifest_path) == manifest

    runner_archive.write_bytes(runner_archive.read_bytes() + b"changed")
    with pytest.raises(ValueError, match="Runner archive"):
        verify_backup_manifest(manifest_path)


@pytest.mark.asyncio
async def test_verify_backup_manifest_checks_declared_local_file_archive(tmp_path):
    from src.runtime.framework_backup_manifest import (
        FrameworkBackupManifest, verify_backup_manifest, write_backup_manifest,
    )
    from src.runtime.framework_database_backup_inventory import FrameworkLocalFileReference
    from src.runtime.framework_local_file_backup import backup_local_files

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
    local_source = tmp_path / "artifact.txt"
    local_source.write_bytes(b"local artifact")
    local_content = local_source.read_bytes()
    local_ref = FrameworkLocalFileReference(artifact_id="artifact", path=str(local_source), status="present",
        sha256=hashlib.sha256(local_content).hexdigest(), size_bytes=len(local_content))
    local_archive = tmp_path / "local.zip"
    local_reference = await backup_local_files((local_ref,), local_archive)
    refs = _reference_models()
    for key, filename in (("postgres", "postgres.dump"), ("mysql", "mysql.sql"), ("redis", "redis.zip")):
        refs[key] = refs[key].model_copy(update={
            "archive_sha256": hashlib.sha256(files[filename]).hexdigest(), "size_bytes": len(files[filename]),
        })
    manifest = FrameworkBackupManifest(
        manifest_id="backup-local-verify", captured_at=datetime.now(timezone.utc),
        postgres=refs["postgres"], mysql=refs["mysql"], redis=refs["redis"],
        closure=closure, closure_file="closure.json", closure_sha256=hashlib.sha256(closure_bytes).hexdigest(),
        local_file_archive=local_reference, local_file_archive_file="local.zip",
    )
    manifest_path = tmp_path / "manifest.json"
    write_backup_manifest(manifest_path, manifest)
    assert verify_backup_manifest(manifest_path) == manifest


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
