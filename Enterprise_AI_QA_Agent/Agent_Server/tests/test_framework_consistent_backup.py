from __future__ import annotations

from datetime import datetime, timedelta, timezone
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from langgraph.checkpoint.base import empty_checkpoint

from src.schemas.session import ToolApprovalRequest
from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness, config, start


@pytest_asyncio.fixture
async def model_reference_harness(checkpoint_harness):
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

    h = checkpoint_harness
    h.calls = PostgresFrameworkModelCalls(h.settings)
    await h.calls.initialize()
    try:
        yield h
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in (h.calls.uploads_table, h.calls.calls_table, h.calls.budgets_table):
                cur.execute(f"DROP TABLE IF EXISTS {table}")


def test_final_checkpoint_only_snapshot_is_rejected_before_restore():
    from src.runtime.framework_consistent_backup import (
        BackupClosureError,
        FrameworkBackupClosure,
        assert_backup_closure_complete,
    )

    closure = FrameworkBackupClosure(
        binding_fingerprint="a" * 64,
        session_id="session-1",
        thread_id="thread-1",
        checkpoint_schema="checkpoint_schema",
        latest_checkpoint_id="terminal",
        latest_checkpoint_namespace="root",
        latest_parent_checkpoint_id="root",
        checkpoint_ids=("terminal",),
        delta_checkpoint_ids=("terminal",),
        application_identities={"session": ("session-1",), "approval": ("approval-1",)},
    )

    with pytest.raises(BackupClosureError, match="ancestor"):
        assert_backup_closure_complete(closure)


def test_backup_closure_file_publication_is_exclusive_and_integrity_reported(tmp_path):
    import hashlib
    import json

    from src.runtime.framework_consistent_backup import FrameworkBackupClosure, write_backup_closure

    closure = FrameworkBackupClosure(binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint", checkpoint_ids=("checkpoint",),
        delta_checkpoint_ids=("checkpoint",), application_identities={"session": ("session",),
            "task": ("task",), "attempt": ("attempt",)})
    destination = tmp_path / "closure.json"

    digest = write_backup_closure(destination, closure)
    original = destination.read_bytes()
    assert digest == hashlib.sha256(original).hexdigest()
    assert json.loads(original)["schema_version"] == closure.schema_version

    with pytest.raises(FileExistsError):
        write_backup_closure(destination, closure)

    assert destination.read_bytes() == original


@pytest.mark.asyncio
async def test_live_capture_keeps_approval_and_delta_ancestor_closure(checkpoint_harness):
    from src.runtime.framework_consistent_backup import capture_backup_closure
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    h = checkpoint_harness
    await start(h)
    approval = ToolApprovalRequest(
        id=f"backup-approval-{uuid4().hex}",
        session_id=h.session_id,
        tool_key="inspect_value",
        tool_name="Inspect value",
        reason="backup closure fixture",
        created_at=datetime.now(timezone.utc),
        metadata={"turn_id": h.binding.turn_id, "call_id": "backup-call"},
    )
    await h.store.save_approval(h.session_id, approval)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        root = empty_checkpoint()
        root["channel_values"] = {"events": []}
        root["channel_versions"] = {"events": 1}
        root_config = await saver.aput(config(h), root, {"source": "loop", "step": 0}, {"events": 1})
        await saver.aput_writes(root_config, [("events", ["root"])], "root-task", "root")
        terminal = empty_checkpoint()
        terminal["channel_values"] = {"events": ["root", "terminal"]}
        terminal["channel_versions"] = {"events": 2}
        terminal_config = await saver.aput(root_config, terminal, {"source": "loop", "step": 1}, {"events": 2})
        await saver.aput_writes(terminal_config, [("events", ["terminal"])], "terminal-task", "terminal")

    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    closure = await capture_backup_closure(
        h.settings,
        source=source,
        checkpoint_config=terminal_config,
    )

    assert closure.latest_checkpoint_id == terminal_config["configurable"]["checkpoint_id"]
    assert set(closure.checkpoint_ids) == {
        root_config["configurable"]["checkpoint_id"],
        terminal_config["configurable"]["checkpoint_id"],
    }
    assert set(closure.delta_checkpoint_ids) == set(closure.checkpoint_ids)
    assert closure.application_identities["session"] == (h.session_id,)
    assert approval.id in closure.application_identities["approval"]
    assert closure.application_identities["task"] == (h.owner.id,)
    assert h.owner.attempt_id in closure.application_identities["attempt"]


@pytest.mark.asyncio
async def test_cli_captures_live_closure_without_opening_object_storage(checkpoint_harness, tmp_path, monkeypatch):
    import hashlib
    import json
    from types import SimpleNamespace

    import src.cli.framework_object_backup as cli
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    h = checkpoint_harness
    await start(h)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        saved = await saver.aput(config(h), empty_checkpoint(), {"source": "loop", "step": 0}, {})
        checkpoint = await saver.aget_tuple(saved)

    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    source_path = tmp_path / "source.json"
    checkpoint_config_path = tmp_path / "checkpoint-config.json"
    output_path = tmp_path / "captured-closure.json"
    source_path.write_text(source.model_dump_json(), encoding="utf-8")
    checkpoint_config_path.write_text(json.dumps(checkpoint.config), encoding="utf-8")
    monkeypatch.setattr(cli, "get_settings", lambda: h.settings)
    monkeypatch.setattr(cli, "ArtifactStorageService",
        lambda _: pytest.fail("Closure capture must not open object storage"))
    args = SimpleNamespace(command="capture-tool-artifact-closure", source=source_path,
        checkpoint_config=checkpoint_config_path, output=output_path)

    result = await cli.execute(args)
    captured = FrameworkBackupClosure.model_validate_json(output_path.read_text(encoding="utf-8"))
    assert result["closure_schema_version"] == captured.schema_version == 4
    assert result["closure_sha256"] == hashlib.sha256(output_path.read_bytes()).hexdigest()
    assert captured.latest_checkpoint_id == checkpoint.config["configurable"]["checkpoint_id"]
    assert "owner_token" not in source_path.read_text(encoding="utf-8")

    monkeypatch.setattr(cli, "capture_backup_closure",
        lambda *args, **kwargs: pytest.fail("Existing closure output must be rejected before another capture"))
    with pytest.raises(FileExistsError):
        await cli.execute(args)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_POSTGRES_TESTS") != "1"
    or os.getenv("RUN_LIVE_REDIS_TESTS") != "1" or os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1",
    reason="requires the existing authorized PostgreSQL/Redis and RustFS services")
async def test_cli_captures_postgres_tool_artifact_then_restores_its_live_rustfs_object(
    checkpoint_harness, tmp_path, monkeypatch,
):
    import json
    from types import SimpleNamespace
    from psycopg import sql

    import src.cli.framework_object_backup as cli
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    h = checkpoint_harness
    await start(h)
    table = f"agent_test_tool_artifact_{uuid4().hex[:12]}"
    h.settings.database.postgres_tool_artifact_table = table
    artifact_id = f"artifact-{uuid4().hex}"
    object_key = f"codex-tool-artifact-e2e/{uuid4().hex}/report.json"
    uri = f"rustfs://{h.settings.storage.rustfs_bucket}/{object_key}"
    content = b"{\"result\":\"postgres-rustfs-e2e\"}"
    service = ArtifactStorageService(h.settings)
    source_path = tmp_path / "source.json"
    checkpoint_config_path = tmp_path / "checkpoint-config.json"
    closure_path = tmp_path / "captured-closure.json"
    archive_path = tmp_path / "captured-tool-artifacts.zip"
    reference_path = tmp_path / "captured-tool-artifacts.reference.json"

    try:
        await service.store_uploaded_bytes(content=content, filename="report.json", object_prefix="",
            object_name=object_key, bucket_name=h.settings.storage.rustfs_bucket, content_type="application/json")
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("""
                CREATE TABLE {} (
                    id TEXT PRIMARY KEY,
                    tool_job_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    trace_id TEXT NOT NULL,
                    tool_key TEXT NOT NULL,
                    artifact_type TEXT NOT NULL,
                    label TEXT NULL,
                    path TEXT NOT NULL,
                    storage_mode TEXT NOT NULL DEFAULT 'path_only',
                    content_text TEXT NOT NULL DEFAULT '',
                    metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL
                )
            """).format(sql.Identifier(table)))
            cur.execute(sql.SQL("""
                INSERT INTO {} (
                    id, tool_job_id, session_id, turn_id, trace_id, tool_key,
                    artifact_type, label, path, storage_mode, content_text, metadata, created_at
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '', '{{}}'::jsonb, %s)
            """).format(sql.Identifier(table)), (
                artifact_id, f"job-{artifact_id}", h.session_id, h.binding.turn_id, "trace", "report",
                "report_json", None, uri, "path_only", datetime.now(timezone.utc),
            ))

        async with h.provider.open(owner=h.owner.runtime_owner) as saver:
            saved = await saver.aput(config(h), empty_checkpoint(), {"source": "loop", "step": 0}, {})
            checkpoint = await saver.aget_tuple(saved)
        source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
        source_path.write_text(source.model_dump_json(), encoding="utf-8")
        checkpoint_config_path.write_text(json.dumps(checkpoint.config), encoding="utf-8")
        monkeypatch.setattr(cli, "get_settings", lambda: h.settings)

        capture_result = await cli.execute(SimpleNamespace(command="capture-tool-artifact-closure",
            source=source_path, checkpoint_config=checkpoint_config_path, output=closure_path))
        closure = FrameworkBackupClosure.model_validate_json(closure_path.read_text(encoding="utf-8"))
        assert capture_result["tool_artifact_reference_count"] == 1
        assert [(item.artifact_id, item.path) for item in closure.tool_artifact_references] == [(artifact_id, uri)]

        dump_result = await cli.execute(SimpleNamespace(command="dump-tool-artifacts", closure=closure_path,
            archive=archive_path, reference=reference_path))
        assert dump_result["archive_created"] is True and dump_result["object_count"] == 1
        await service.delete_object_uri(uri)
        assert await cli.execute(SimpleNamespace(command="restore", archive=archive_path,
            reference=reference_path)) == {"created": 1, "existing": 0}
        assert (await service.read_object_uri(uri))["content"] == content
    finally:
        try:
            await service.delete_object_uri(uri)
        finally:
            await service.close()
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


@pytest.mark.asyncio
async def test_live_capture_includes_tool_artifact_path_references(checkpoint_harness):
    from psycopg import sql

    from src.runtime.framework_consistent_backup import (
        BackupClosureError,
        assert_backup_closure_complete,
        capture_backup_closure,
    )
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    h = checkpoint_harness
    await start(h)
    table = f"agent_test_tool_artifact_{uuid4().hex[:12]}"
    h.settings.database.postgres_tool_artifact_table = table
    artifacts = (
        (f"artifact-rustfs-{uuid4().hex}", f"rustfs://qa-test/{uuid4().hex}/report.json", "path_only", ""),
        (f"artifact-inline-{uuid4().hex}", "inline://artifact", "inline_text", "{\"result\":\"saved\"}"),
    )
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("""
                CREATE TABLE {} (
                    id TEXT PRIMARY KEY,
                    tool_job_id TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    turn_id TEXT NOT NULL,
                    trace_id TEXT NOT NULL,
                    tool_key TEXT NOT NULL,
                    artifact_type TEXT NOT NULL,
                    label TEXT NULL,
                    path TEXT NOT NULL,
                    storage_mode TEXT NOT NULL DEFAULT 'path_only',
                    content_text TEXT NOT NULL DEFAULT '',
                    metadata JSONB NOT NULL DEFAULT '{{}}'::jsonb,
                    created_at TIMESTAMPTZ NOT NULL
                )
            """).format(sql.Identifier(table)))
            for artifact_id, path, storage_mode, content_text in artifacts:
                cur.execute(sql.SQL("""
                    INSERT INTO {} (
                        id, tool_job_id, session_id, turn_id, trace_id, tool_key,
                        artifact_type, label, path, storage_mode, content_text, metadata, created_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, '{{}}'::jsonb, %s)
                """).format(sql.Identifier(table)), (
                    artifact_id, f"job-{artifact_id}", h.session_id, h.binding.turn_id, "trace",
                    "report", "report_json", None, path, storage_mode, content_text, datetime.now(timezone.utc),
                ))

        async with h.provider.open(owner=h.owner.runtime_owner) as saver:
            saved = await saver.aput(config(h), empty_checkpoint(), {"source": "loop", "step": 0}, {})
            checkpoint = await saver.aget_tuple(saved)
        source = RuntimeCheckpointSource.model_validate(
            h.owner.runtime_owner.model_dump(exclude={"owner_token"})
        )
        closure = await capture_backup_closure(h.settings, source=source, checkpoint_config=checkpoint.config)

        observed = {(item.artifact_id, item.path, item.storage_mode, item.database_content_available)
            for item in closure.tool_artifact_references}
        assert observed == {(artifact_id, path, storage_mode, bool(content_text))
            for artifact_id, path, storage_mode, content_text in artifacts}
        assert set(closure.application_identities["tool_artifact"]) == {item[0] for item in artifacts}
        assert all(set(item.model_dump()) == {"artifact_id", "path", "storage_mode", "database_content_available"}
            for item in closure.tool_artifact_references)
        incomplete = closure.model_copy(update={
            "tool_artifact_references": closure.tool_artifact_references[:-1],
        })
        with pytest.raises(BackupClosureError, match="ToolArtifact path reference closure is incomplete"):
            assert_backup_closure_complete(incomplete)
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


@pytest.mark.asyncio
async def test_backup_tool_artifact_objects_archives_rustfs_and_restores_exact_bytes(tmp_path):
    import hashlib
    import json
    import zipfile

    from src.runtime.framework_consistent_backup import (
        FrameworkBackupArtifactReference,
        FrameworkBackupClosure,
        backup_tool_artifact_objects,
    )
    from src.runtime.framework_object_backup import restore_framework_objects

    uri = "rustfs://backup-test/session/report.json"
    content = b"{\"result\":\"verified\"}"
    refs = (
        FrameworkBackupArtifactReference(artifact_id="artifact-rustfs", path=uri, storage_mode="path_only",
            database_content_available=False),
        FrameworkBackupArtifactReference(artifact_id="artifact-inline", path="inline://artifact",
            storage_mode="inline_text", database_content_available=True),
    )
    closure = FrameworkBackupClosure(binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint", checkpoint_ids=("checkpoint",),
        delta_checkpoint_ids=("checkpoint",), application_identities={"session": ("session",),
            "task": ("task",), "attempt": ("attempt",), "tool_artifact": tuple(item.artifact_id for item in refs)},
        tool_artifact_references=refs)

    class ObjectStorage:
        def __init__(self):
            self.objects = {uri: (content, "application/json")}

        async def read_object_uri(self, object_uri):
            return {"content": self.objects[object_uri][0], "content_type": self.objects[object_uri][1]}

        async def restore_object_uri_if_absent(self, object_uri, *, content, content_type):
            if object_uri in self.objects:
                return False
            self.objects[object_uri] = (content, content_type)
            return True

    storage = ObjectStorage()
    archive_path = tmp_path / "tool-artifacts.zip"
    reference = await backup_tool_artifact_objects(storage, closure, archive_path, bucket_name="backup-test")

    assert reference.object_count == 1
    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert manifest["objects"] == [{
        "storage_uri": uri,
        "sha256": hashlib.sha256(content).hexdigest(),
        "size_bytes": len(content),
        "content_type": "application/json",
    }]
    storage.objects.clear()
    assert await restore_framework_objects(storage, archive_path, reference) == {"created": 1, "existing": 0}
    assert storage.objects[uri] == (content, "application/json")


@pytest.mark.asyncio
@pytest.mark.parametrize("destination_state", ["existing", "missing_parent"])
async def test_backup_tool_artifact_objects_preflights_destination_before_object_reads(tmp_path, destination_state):
    from src.runtime.framework_consistent_backup import (
        FrameworkBackupArtifactReference,
        FrameworkBackupClosure,
        backup_tool_artifact_objects,
    )

    uri = "rustfs://backup-test/session/report.json"
    artifact = FrameworkBackupArtifactReference(artifact_id="artifact-rustfs", path=uri,
        storage_mode="path_only", database_content_available=False)
    closure = FrameworkBackupClosure(binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint", checkpoint_ids=("checkpoint",),
        delta_checkpoint_ids=("checkpoint",), application_identities={"session": ("session",),
            "task": ("task",), "attempt": ("attempt",), "tool_artifact": (artifact.artifact_id,)},
        tool_artifact_references=(artifact,))

    class NoRead:
        async def read_object_uri(self, object_uri):
            pytest.fail("Object bytes were read before checking the archive destination")

    if destination_state == "existing":
        destination = tmp_path / "occupied.zip"
        destination.write_bytes(b"preserve-existing-archive")
        expected_error = FileExistsError
    else:
        destination = tmp_path / "missing-parent" / "archive.zip"
        expected_error = FileNotFoundError

    with pytest.raises(expected_error):
        await backup_tool_artifact_objects(NoRead(), closure, destination, bucket_name="backup-test")

    if destination_state == "existing":
        assert destination.read_bytes() == b"preserve-existing-archive"
    else:
        assert not destination.parent.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("path,storage_mode,database_content_available", [
    ("C:/artifacts/report.bin", "path_only", False),
    ("inline://artifact", "inline_text", False),
])
async def test_backup_tool_artifact_objects_rejects_unrestorable_paths(
    tmp_path, path, storage_mode, database_content_available,
):
    from src.runtime.framework_consistent_backup import (
        BackupClosureError,
        FrameworkBackupArtifactReference,
        FrameworkBackupClosure,
        backup_tool_artifact_objects,
    )

    artifact = FrameworkBackupArtifactReference(artifact_id="artifact-unrestorable", path=path,
        storage_mode=storage_mode, database_content_available=database_content_available)
    closure = FrameworkBackupClosure(binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint", checkpoint_ids=("checkpoint",),
        delta_checkpoint_ids=("checkpoint",), application_identities={"session": ("session",),
            "task": ("task",), "attempt": ("attempt",), "tool_artifact": (artifact.artifact_id,)},
        tool_artifact_references=(artifact,))
    destination = tmp_path / "must-not-exist.zip"

    with pytest.raises(BackupClosureError, match="does not have a restorable object reference"):
        await backup_tool_artifact_objects(object(), closure, destination, bucket_name="qa-agent")

    assert not destination.exists()


@pytest.mark.asyncio
async def test_backup_tool_artifact_objects_rejects_uri_outside_configured_bucket(tmp_path):
    from src.runtime.framework_consistent_backup import (
        BackupClosureError,
        FrameworkBackupArtifactReference,
        FrameworkBackupClosure,
        backup_tool_artifact_objects,
    )

    artifact = FrameworkBackupArtifactReference(artifact_id="artifact-foreign-bucket",
        path="rustfs://other-bucket/session/report.bin", storage_mode="path_only",
        database_content_available=False)
    closure = FrameworkBackupClosure(binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint", checkpoint_ids=("checkpoint",),
        delta_checkpoint_ids=("checkpoint",), application_identities={"session": ("session",),
            "task": ("task",), "attempt": ("attempt",), "tool_artifact": (artifact.artifact_id,)},
        tool_artifact_references=(artifact,))
    destination = tmp_path / "foreign-bucket-must-not-publish.zip"

    with pytest.raises(BackupClosureError, match="outside the configured backup bucket"):
        await backup_tool_artifact_objects(object(), closure, destination, bucket_name="qa-agent")

    assert not destination.exists()


@pytest.mark.asyncio
async def test_backup_tool_artifact_objects_rejects_legacy_closure_missing_paths(tmp_path):
    from src.runtime.framework_consistent_backup import (
        BackupClosureError,
        FrameworkBackupClosure,
        backup_tool_artifact_objects,
    )

    closure = FrameworkBackupClosure(schema_version=2, binding_fingerprint="b" * 64,
        session_id="session", thread_id="thread", checkpoint_schema="backup_test",
        latest_checkpoint_id="checkpoint", checkpoint_ids=("checkpoint",), delta_checkpoint_ids=("checkpoint",),
        application_identities={"session": ("session",), "task": ("task",), "attempt": ("attempt",),
            "tool_artifact": ("artifact-legacy",)})
    destination = tmp_path / "legacy-must-not-publish.zip"

    with pytest.raises(BackupClosureError, match="does not include ToolArtifact paths"):
        await backup_tool_artifact_objects(object(), closure, destination, bucket_name="qa-agent")

    assert not destination.exists()


@pytest.mark.asyncio
async def test_backup_tool_artifact_objects_does_not_create_empty_archive_for_inline_only():
    from src.runtime.framework_consistent_backup import (
        FrameworkBackupArtifactReference,
        FrameworkBackupClosure,
        backup_tool_artifact_objects,
    )

    artifact = FrameworkBackupArtifactReference(artifact_id="artifact-inline", path="inline://artifact",
        storage_mode="inline_text", database_content_available=True)
    closure = FrameworkBackupClosure(binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint", checkpoint_ids=("checkpoint",),
        delta_checkpoint_ids=("checkpoint",), application_identities={"session": ("session",),
            "task": ("task",), "attempt": ("attempt",), "tool_artifact": (artifact.artifact_id,)},
        tool_artifact_references=(artifact,))

    assert await backup_tool_artifact_objects(object(), closure, "unused.zip", bucket_name="qa-agent") is None


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS") != "1", reason="requires the existing authorized RustFS service")
async def test_live_rustfs_backups_and_restores_tool_artifact_from_captured_path(tmp_path):
    import os

    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.core.config import get_settings
    from src.runtime.framework_consistent_backup import (
        FrameworkBackupArtifactReference,
        FrameworkBackupClosure,
        backup_tool_artifact_objects,
    )
    from src.runtime.framework_object_backup import restore_framework_objects

    settings = get_settings().model_copy(deep=True)
    settings.storage.rustfs_endpoint = os.getenv("QA_LIVE_RUSTFS_ENDPOINT", settings.storage.rustfs_endpoint)
    service = ArtifactStorageService(settings)
    artifact_key = f"codex-tool-artifact-backup/{uuid4().hex}/report.json"
    uri = f"rustfs://{settings.storage.rustfs_bucket}/{artifact_key}"
    content = b"{\"result\":\"live-rustfs-restore\"}"
    artifact = FrameworkBackupArtifactReference(artifact_id=f"artifact-{uuid4().hex}", path=uri,
        storage_mode="path_only", database_content_available=False)
    closure = FrameworkBackupClosure(binding_fingerprint="b" * 64, session_id="session", thread_id="thread",
        checkpoint_schema="backup_test", latest_checkpoint_id="checkpoint", checkpoint_ids=("checkpoint",),
        delta_checkpoint_ids=("checkpoint",), application_identities={"session": ("session",),
            "task": ("task",), "attempt": ("attempt",), "tool_artifact": (artifact.artifact_id,)},
        tool_artifact_references=(artifact,))
    archive_path = tmp_path / "live-tool-artifact.zip"

    try:
        await service.store_uploaded_bytes(content=content, filename="report.json", object_prefix="",
            object_name=artifact_key, bucket_name=settings.storage.rustfs_bucket, content_type="application/json")
        reference = await backup_tool_artifact_objects(service, closure, archive_path,
            bucket_name=settings.storage.rustfs_bucket)
        assert reference.object_count == 1
        await service.delete_object_uri(uri)
        assert await restore_framework_objects(service, archive_path, reference) == {"created": 1, "existing": 0}
        assert (await service.read_object_uri(uri))["content"] == content
    finally:
        await service.delete_object_uri(uri)
        await service.close()


@pytest.mark.asyncio
async def test_live_capture_includes_every_model_evidence_object_reference(model_reference_harness, tmp_path):
    import hashlib
    import json
    import zipfile

    from src.schemas.framework_model_call import (
        FrameworkModelBudget, FrameworkModelCallIntent, FrameworkModelObject, model_evidence_prefix,
    )
    from src.runtime.framework_consistent_backup import capture_backup_closure
    from src.runtime.framework_object_backup import backup_framework_objects, restore_framework_objects
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    h = model_reference_harness
    await start(h)
    await h.calls.freeze(h.owner.runtime_owner, FrameworkModelBudget(
        max_calls=8, max_tokens=10_000, deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
        model_config_fingerprints={"primary": h.binding.model_config_fingerprint}))

    def reference(name: str, content: bytes) -> FrameworkModelObject:
        return FrameworkModelObject(storage_uri=f"rustfs://closure-test/{name}",
            sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))

    request, response = reference("request.json", b"request"), reference("response.json", b"response")
    wire_request, wire_response = reference("wire-request.bin", b"wire-request"), reference("wire-response.bin", b"wire-response")
    intent = FrameworkModelCallIntent(position_version=1, attempt_id="closure-attempt",
        logical_call_id="closure-call", branch_id="root", purpose="agent", model_key="primary",
        model_config_fingerprint=h.binding.model_config_fingerprint, transport="openai_chat_completions",
        request_sha256=request.sha256, reserved_input_tokens=0, reserved_output_tokens=1)
    await h.calls.prepare_initial(h.owner.runtime_owner, intent, request=request)
    assert (await h.calls.start(h.owner.runtime_owner, intent.attempt_id))[1]
    response_record = await h.calls.append_response_observation(h.owner.runtime_owner, intent.attempt_id,
        response=response, response_kind="model_invocation_result")
    wire_record = await h.calls.append_wire_observation(h.owner.runtime_owner, intent.attempt_id,
        observation={"request": wire_request, "response": wire_response, "attempt_sequence": 1,
            "response_status_code": 200, "response_complete": True})

    upload_id = uuid4().hex
    upload_content = b"pending-upload"
    upload = FrameworkModelObject(storage_uri=f"rustfs://{h.settings.storage.rustfs_bucket}/"
        + model_evidence_prefix(h.binding.binding_id, intent.attempt_id, upload_id) + "/response.json",
        sha256=hashlib.sha256(upload_content).hexdigest(), size_bytes=len(upload_content))
    await h.calls.prepare_evidence_upload(h.owner.runtime_owner, intent, upload_id=upload_id,
        stage="response", target=upload)

    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        root_config = await saver.aput(config(h), empty_checkpoint(), {"source": "loop", "step": 0}, {})
        checkpoint = await saver.aget_tuple(root_config)
    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    closure = await capture_backup_closure(h.settings, source=source, checkpoint_config=checkpoint.config)
    observed = {(item.attempt_id, item.origin, item.source_id, item.reference) for item in
        closure.model_evidence_objects}
    expected = {
        (intent.attempt_id, "call_request", None, request),
        (intent.attempt_id, "response_observation", response_record.observation_id, response),
        (intent.attempt_id, "wire_request", wire_record.observation_id, wire_request),
        (intent.attempt_id, "wire_response", wire_record.observation_id, wire_response),
        (intent.attempt_id, "upload_target", upload_id, upload),
    }
    assert observed == expected
    assert len(closure.model_evidence_objects) == 5

    object_bytes = {
        request.storage_uri: (b"request", "application/octet-stream"),
        response.storage_uri: (b"response", "application/octet-stream"),
        wire_request.storage_uri: (b"wire-request", "application/octet-stream"),
        wire_response.storage_uri: (b"wire-response", "application/octet-stream"),
        upload.storage_uri: (upload_content, "application/octet-stream"),
    }

    class ObjectStorage:
        def __init__(self, values):
            self.values = dict(values)

        async def read_object_uri(self, uri):
            content, content_type = self.values[uri]
            return {"content": content, "content_type": content_type}

        async def restore_object_uri_if_absent(self, uri, *, content, content_type):
            if uri in self.values:
                return False
            self.values[uri] = (content, content_type)
            return True

    object_storage = ObjectStorage(object_bytes)
    archive_path = tmp_path / "model-evidence-closure.zip"
    archive_reference = await backup_framework_objects(
        object_storage,
        (item.reference for item in closure.model_evidence_objects),
        archive_path,
    )
    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
    assert {
        (item["storage_uri"], item["sha256"], item["size_bytes"])
        for item in manifest["objects"]
    } == {(item.reference.storage_uri, item.reference.sha256, item.reference.size_bytes)
        for item in closure.model_evidence_objects}

    object_storage.values.clear()
    assert await restore_framework_objects(object_storage, archive_path, archive_reference) == {
        "created": 5, "existing": 0,
    }
    assert object_storage.values == object_bytes


def test_backup_closure_rejects_conflicting_object_bytes_for_the_same_uri():
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure, FrameworkBackupObjectReference
    from src.schemas.framework_model_call import FrameworkModelObject

    uri = "rustfs://closure-test/shared-response.bin"
    common = dict(binding_id="binding", attempt_id="attempt", reference=FrameworkModelObject(
        storage_uri=uri, sha256="a" * 64, size_bytes=1))
    with pytest.raises(ValueError, match="conflicting model object identities"):
        FrameworkBackupClosure(binding_fingerprint="b" * 64, session_id="session", thread_id="turn",
            checkpoint_schema="checkpoint_schema", latest_checkpoint_id="checkpoint",
            checkpoint_ids=("checkpoint",), application_identities={"session": ("session",),
                "task": ("task",), "attempt": ("attempt",)}, model_evidence_objects=(
                    FrameworkBackupObjectReference(origin="call_request", **common),
                    FrameworkBackupObjectReference(origin="upload_target", **{
                        **common, "reference": FrameworkModelObject(storage_uri=uri, sha256="c" * 64, size_bytes=1)}),
                ))


@pytest.mark.asyncio
async def test_actual_official_delta_graph_does_not_require_a_blob_for_each_version(checkpoint_harness):
    from langgraph.graph import StateGraph, START, END
    from src.runtime.framework_consistent_backup import capture_backup_closure
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from tests.test_framework_checkpoint_fencing import DeltaState

    h = checkpoint_harness
    await start(h)
    builder = StateGraph(DeltaState)
    builder.add_node("append", lambda state: {"events": ["node"]})
    builder.add_edge(START, "append")
    builder.add_edge("append", END)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        graph = builder.compile(checkpointer=saver)
        returned = await graph.ainvoke({"events": ["input"]}, config(h), durability="sync")
        saved = await graph.aget_state(config(h))
        assert saved.values == returned == {"events": ["input", "node"]}
        history = await saver.aget_delta_channel_history(config=saved.config, channels=["events"])
        assert history["events"]["writes"]
    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    closure = await capture_backup_closure(h.settings, source=source, checkpoint_config=saved.config)
    assert closure.latest_checkpoint_id == saved.config["configurable"]["checkpoint_id"]
    assert len(closure.checkpoint_ids) > 1 and closure.checkpoint_write_keys


@pytest.mark.asyncio
async def test_live_capture_includes_prior_session_bindings_but_excludes_other_sessions(model_reference_harness):
    import hashlib
    from types import SimpleNamespace

    from src.domain.models import SessionRecord
    from src.runtime.framework_consistent_backup import capture_backup_closure
    from src.schemas.framework_model_call import (
        FrameworkModelBudget, FrameworkModelCallIntent, FrameworkModelObject, model_evidence_prefix,
    )
    from src.schemas.runtime_binding import RuntimeCheckpointSource
    from src.schemas.session import SessionStatus
    from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload

    h = model_reference_harness
    await start(h)

    async def populate(owner, label):
        binding = owner.runtime_owner.binding
        await h.calls.freeze(owner.runtime_owner, FrameworkModelBudget(max_calls=8, max_tokens=10_000,
            deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            model_config_fingerprints={"primary": binding.model_config_fingerprint}))
        content = label.encode()
        request = FrameworkModelObject(storage_uri=f"rustfs://closure-test/{label}/request.json",
            sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))
        # Same physical attempt ID across bindings is legal and must not dedupe
        # the previous Turn's distinct source identities.
        intent = FrameworkModelCallIntent(position_version=1, attempt_id="cross-turn-attempt",
            logical_call_id="cross-turn-call", branch_id="root", purpose="agent", model_key="primary",
            model_config_fingerprint=binding.model_config_fingerprint, transport="openai_chat_completions",
            request_sha256=request.sha256, reserved_input_tokens=0, reserved_output_tokens=1)
        await h.calls.prepare_initial(owner.runtime_owner, intent, request=request)
        assert (await h.calls.start(owner.runtime_owner, intent.attempt_id))[1]
        response = request.model_copy(update={"storage_uri": f"rustfs://closure-test/{label}/response.json"})
        observation = await h.calls.append_response_observation(owner.runtime_owner, intent.attempt_id,
            response=response, response_kind="model_invocation_result")
        upload_id = uuid4().hex
        upload = request.model_copy(update={"storage_uri": f"rustfs://{h.settings.storage.rustfs_bucket}/"
            + model_evidence_prefix(binding.binding_id, intent.attempt_id, upload_id) + "/response.json"})
        await h.calls.prepare_evidence_upload(owner.runtime_owner, intent, upload_id=upload_id,
            stage="response", target=upload)
        await h.calls.complete(owner.runtime_owner, intent.attempt_id, usage=None,
            response_id=observation.observation_id)
        return {(binding.binding_id, "call_request", None, request),
            (binding.binding_id, "response_observation", observation.observation_id, response),
            (binding.binding_id, "upload_target", upload_id, upload)}

    previous = await populate(h.owner, "previous")
    await h.tasks.finish(h.owner, status="completed", result_status="completed")
    session = await h.store.get_session(h.session_id)
    session.status = SessionStatus.idle
    await h.store.save_session(session)
    latest_binding = make_binding(h.session_id, f"turn-{uuid4().hex}")
    task = await h.tasks.submit_v2(make_command(h, latest_binding), make_payload(),
        make_message(h, latest_binding), idempotency_key=uuid4().hex)
    latest = await h.tasks.claim(task.id, worker_id="latest-owner", expected_binding=latest_binding)
    await start(h, latest)
    current = await populate(latest, "current")

    foreign_id = str(uuid4())
    await h.store.save_session(SessionRecord(id=foreign_id, title="Foreign closure control",
        status=SessionStatus.idle, session_mode=session.session_mode, runtime_mode=session.runtime_mode,
        mode_key=session.mode_key, created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc)))
    foreign_h = SimpleNamespace(session_id=foreign_id)
    foreign_binding = make_binding(foreign_id, f"turn-{uuid4().hex}")
    foreign_task = await h.tasks.submit_v2(make_command(foreign_h, foreign_binding), make_payload(),
        make_message(foreign_h, foreign_binding), idempotency_key=uuid4().hex)
    foreign = await h.tasks.claim(foreign_task.id, worker_id="foreign-owner", expected_binding=foreign_binding)
    await start(h, foreign)
    foreign_objects = await populate(foreign, "foreign")
    before = {binding.binding_id: (await h.calls.snapshot(binding)).model_dump(mode="json")
        for binding in (h.binding, latest_binding, foreign_binding)}

    checkpoint_config = {"configurable": {"thread_id": latest_binding.thread_id, "checkpoint_ns": ""}}
    async with h.provider.open(owner=latest.runtime_owner) as saver:
        saved = await saver.aput(checkpoint_config, empty_checkpoint(), {"source": "loop", "step": 0}, {})
    source = RuntimeCheckpointSource.model_validate(latest.runtime_owner.model_dump(exclude={"owner_token"}))
    closure = await capture_backup_closure(h.settings, source=source, checkpoint_config=saved)
    observed = {(item.binding_id, item.origin, item.source_id, item.reference)
        for item in closure.model_evidence_objects}
    assert observed == previous | current
    assert observed.isdisjoint(foreign_objects)
    assert closure.application_identities["runtime_binding"] == tuple(sorted(
        (h.binding.binding_id, latest_binding.binding_id)))
    assert closure.binding_fingerprint == latest_binding.fingerprint
    assert closure.latest_checkpoint_id == saved["configurable"]["checkpoint_id"]
    assert before == {binding.binding_id: (await h.calls.snapshot(binding)).model_dump(mode="json")
        for binding in (h.binding, latest_binding, foreign_binding)}
