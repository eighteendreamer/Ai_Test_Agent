"""One stopped test producer, four real stores and the independent restore CLI.

Only UUID databases/keys/objects created by the imported fixtures are changed.
No service startup, real model provider, deployment-wide quiescence or domain execution.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4

from deepagents import create_deep_agent
from botocore.exceptions import ClientError
from langchain_core.messages import AIMessage, messages_to_dict
import pytest
from redis.asyncio import Redis

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.compatibility.runner_journal import RunnerJournal
from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.application.runtime.tool_job_service import ToolJobService
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.execution_context import framework_owner_scope
from src.runtime.framework_backup_manifest import FrameworkBackupManifest, verify_backup_manifest, write_backup_manifest
from src.runtime.framework_consistent_backup import capture_backup_closure, backup_tool_artifact_objects, write_backup_closure
from src.runtime.framework_mysql_backup import backup_mysql_tables, validate_mysql_restore_target
from src.runtime.framework_postgres_backup import backup_postgres_database
from src.runtime.framework_redis_backup import backup_redis_keys
from src.runtime.framework_runner_backup import backup_runner_files
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.runtime_binding import RuntimeCheckpointSource
from src.schemas.session import ApprovalDecisionRequest
from src.schemas.tool_job import ToolArtifactRecord
from tests.framework_backup_trial import mysql_table_hashes
from tests.test_agent_task_dispatch import harness, build_services
from tests.test_framework_approval_continuation import continuation_harness, claim_decision, receipt
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_recovery import outbox
from tests.test_framework_approval_runtime import runtime_harness, build_runtime
from tests.test_framework_checkpoint_fencing import checkpoint_harness, config
from tests.test_framework_mysql_backup import mysql_pair, mysql_tools, populate
from tests.test_framework_postgres_backup import backup_databases, postgres_commands, database_rows, inspect_in_new_process
from tests.test_framework_tool_bridge import Model


pytestmark = pytest.mark.skipif(any(os.getenv(name) != "1" for name in (
    "RUN_LIVE_POSTGRES_TESTS", "RUN_LIVE_REDIS_TESTS", "RUN_LIVE_MYSQL_BACKUP_TESTS", "RUN_LIVE_RUSTFS_TESTS")),
    reason="requires existing authorized PG/MySQL/Redis/RustFS services and installed native clients")


@pytest.mark.asyncio
async def test_manifest_cli_restores_four_stores_and_consumes_original_pending_approval(
    runtime_harness, backup_databases, postgres_commands, mysql_pair, mysql_tools, tmp_path, monkeypatch,
):
    h = runtime_harness
    mysql_source, mysql_target = mysql_pair
    tables = populate(mysql_source)
    source = h.settings.model_copy(deep=True)
    source.database.mysql_database = mysql_source.database.mysql_database
    source.database.llm_model_table = mysql_source.database.llm_model_table
    source.storage.rustfs_endpoint = os.getenv("QA_LIVE_RUSTFS_ENDPOINT", source.storage.rustfs_endpoint)
    target = source.model_copy(deep=True)
    target.database.postgres_database = backup_databases.target_name
    target.database.mysql_database = mysql_target.database.mysql_database
    objects = ArtifactStorageService(source)
    binary_redis = Redis.from_url(source.database.redis_url, decode_responses=False)
    stream = h.prefix + ":manifest:deliveries"
    keys = (stream, h.prefix + ":manifest:binary", h.prefix + ":manifest:ttl", h.prefix + ":manifest:absent")
    queue = RedisTaskQueue(source.database.redis_url, stream=stream, group="manifest-original", retention_seconds=0)
    key = f"codex-manifest-restore/{uuid4().hex}/evidence.json"
    uri = f"rustfs://{source.storage.rustfs_bucket}/{key}"
    content = b'{"evidence":"original-tool-artifact"}'
    restored = None
    object_created = False
    model_calls = []
    journal_path = tmp_path / "source-runner.sqlite3"
    journal = RunnerJournal(journal_path, base_url="http://test", runner_id="manifest-runner")
    try:
        journal._db.execute("PRAGMA journal_mode=WAL")
        journal._db.execute("PRAGMA wal_autocheckpoint=0")
        journal._db.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        journal.enqueue([{"task_id": "runner-task", "metadata": {"assignment_id": "runner-assignment"}}])
        journal.update("runner-assignment", "executing")
        journal.begin_external_execution(journal.entries()[0]["task"])
        journal.begin_poll(limit=1, sequence=1, epoch="manifest-poll")
        runner_entries, runner_poll = journal.entries(), journal.pending_poll()
        runner_source_files = (journal_path, Path(str(journal_path) + "-wal"), Path(str(journal_path) + ".lock"))
        runner_before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in runner_source_files}
        # Refuse implicit bucket provisioning. These are the existing authorized
        # services; every changed identity below belongs to this test.
        await asyncio.to_thread(objects._rustfs_client().head_bucket, Bucket=source.storage.rustfs_bucket)
        assert not await binary_redis.exists(*keys)
        await queue.connect()
        h.sessions._runtime_service = h.runtime
        monitor = asyncio.create_task(asyncio.Event().wait())
        try:
            b = await claim_decision(h)
            partial = await h.sessions.execute_claimed_approval(b, ownership_monitor=monitor)
            assert partial.session.status.value == "waiting_approval"
            await objects.store_uploaded_bytes(content=content, filename="evidence.json", object_prefix="",
                object_name=key, content_type="application/json")
            object_created = True
            artifact = ToolArtifactRecord(id=uuid4().hex, tool_job_id=h.proposals["B"].job.id,
                session_id=h.session_id, turn_id=h.binding.turn_id, trace_id="manifest-restore",
                tool_key="inspect_value", artifact_type="evidence", path=uri, created_at=datetime.utcnow())
            with framework_owner_scope(b.runtime_owner):
                await h.job_store.save_artifact(artifact)
            await h.tasks.finish(b, status="completed", result_status="waiting_approval")
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)
        assert h.effects == [("B", h.proposals["B"].job.id)]
        original_receipt = receipt(h)
        a = await h.dispatcher.submit_approval(h.session_id, h.proposals["A"].approval.id,
            ApprovalDecisionRequest(decision="approved"))
        command = outbox(h, a.task.id)["payload"]
        message_id = await queue.enqueue(command)
        delivery, = await queue.consume(consumer="source-stopped", count=1, block_ms=1)
        assert delivery.message_id == message_id and delivery.payload == command
        await binary_redis.set(keys[1], b"\x00original\xff")
        await binary_redis.set(keys[2], b"original-lease", px=120_000)

        # The only test producer has finished and its monitor is joined. No
        # Worker/API/background relay exists in this fixture. Keep the source
        # untouched until all archives and restored consumers are verified.
        checkpoint_source = RuntimeCheckpointSource.model_validate(b.runtime_owner.model_dump(exclude={"owner_token"}))
        async with h.provider.open(source=checkpoint_source) as reader:
            graph = create_deep_agent(model=Model(responses=[AIMessage(content="unused")]), tools=[], checkpointer=reader)
            native = await graph.aget_state(config(h))
        await h.provider.close()
        pg_before = await asyncio.to_thread(database_rows, source)
        mysql_before = await asyncio.to_thread(mysql_table_hashes, mysql_source, tables)
        redis_before = {name: (await binary_redis.dump(name), await binary_redis.pexpiretime(name)) for name in keys}
        pending_before = await queue.pending()
        closure = await capture_backup_closure(source, source=checkpoint_source, checkpoint_config=native.config)
        assert closure.application_identities["tool_artifact"] == (artifact.id,)
        assert [(item.artifact_id, item.path) for item in closure.tool_artifact_references] == [(artifact.id, uri)]
        assert not closure.model_evidence_objects  # This sample restores ToolArtifact bytes, not a model ledger.
        closure_sha = write_backup_closure(tmp_path / "closure.json", closure)
        pg_reference = await asyncio.to_thread(backup_postgres_database, source, tmp_path / "postgres.dump",
            dump_command=postgres_commands[0])
        mysql_reference = await asyncio.to_thread(backup_mysql_tables, mysql_source, tables, tmp_path / "mysql.sql",
            client_options=mysql_tools[2], dump_command=mysql_tools[0])
        redis_reference = await backup_redis_keys(binary_redis, list(keys), tmp_path / "redis.zip")
        object_reference = await backup_tool_artifact_objects(objects, closure, tmp_path / "objects.zip",
            bucket_name=source.storage.rustfs_bucket)
        runner_reference = await backup_runner_files((("runner_journal", journal_path),), tmp_path / "runner.zip")
        for reference in (pg_reference, mysql_reference):
            assert reference.command_output.stdout == reference.command_output.stderr == b""
        manifest = FrameworkBackupManifest(manifest_id=uuid4().hex, captured_at=datetime.now(timezone.utc),
            postgres=pg_reference, mysql=mysql_reference, redis=redis_reference,
            closure=closure, closure_file="closure.json", closure_sha256=closure_sha,
            object_archive=object_reference, object_archive_file="objects.zip",
            runner_archive=runner_reference, runner_archive_file="runner.zip")
        path = tmp_path / "manifest.json"
        write_backup_manifest(path, manifest)
        assert verify_backup_manifest(path).model_dump(mode="json") == manifest.model_dump(mode="json")
        assert await asyncio.to_thread(database_rows, source) == pg_before
        assert await asyncio.to_thread(mysql_table_hashes, mysql_source, tables) == mysql_before

        await binary_redis.delete(*keys)
        await objects.delete_object_uri(uri)
        assert not await binary_redis.exists(*keys)
        assert await asyncio.to_thread(database_rows, target) == {}
        with pytest.raises(ClientError) as missing:
            await asyncio.to_thread(objects._rustfs_client().head_object, Bucket=source.storage.rustfs_bucket, Key=key)
        assert missing.value.response["ResponseMetadata"]["HTTPStatusCode"] == 404
        environment = {name: value for name, value in os.environ.items()
            if name.upper().split("__")[0] not in {"DATABASE", "STORAGE", "DEEP_AGENTS"}}
        environment.update(DATABASE=target.database.model_dump_json(), STORAGE=source.storage.model_dump_json(),
            DEEP_AGENTS=target.deep_agents.model_dump_json())
        runner_target = tmp_path / "restored-runner"
        runner_target.mkdir()
        arguments = [sys.executable, "-m", "src.cli.framework_backup_restore", "--manifest", str(path),
            "--postgres-database", target.database.postgres_database, "--mysql-database", target.database.mysql_database,
            "--mysql-client-options", mysql_tools[2], "--redis-database",
            str(binary_redis.connection_pool.connection_kwargs.get("db", 0)),
            "--runner-destination-root", str(runner_target)]
        for variable, option in (("FRAMEWORK_BACKUP_POSTGRES_CONTAINER", "--postgres-docker-container"),
            ("FRAMEWORK_BACKUP_MYSQL_CONTAINER", "--mysql-docker-container")):
            if os.getenv(variable):
                arguments += [option, os.environ[variable]]
        async def restore_cli(label):
            observed = await asyncio.to_thread(subprocess.run, arguments, env=environment, capture_output=True,
                cwd=Path(__file__).resolve().parents[1], timeout=120)
            (tmp_path / (label + ".stdout")).write_bytes(observed.stdout)
            (tmp_path / (label + ".stderr")).write_bytes(observed.stderr)
            return observed

        # A real pre-existing conflict must fail before the first target write.
        # This object belongs to this test's exact UUID URI; no shared object
        # or archive is changed to exercise the negative path.
        await objects.store_uploaded_bytes(content=b"owned-preflight-conflict", filename="evidence.json",
            object_prefix="", object_name=key, content_type="application/json")
        rejected = await restore_cli("conflict-preflight")
        assert rejected.returncode == 1 and not rejected.stdout.strip()
        assert b'"recovery_phase":"preflight.objects"' in rejected.stderr
        assert await asyncio.to_thread(database_rows, target) == {}
        await asyncio.to_thread(validate_mysql_restore_target, mysql_target)
        assert not await binary_redis.exists(*keys)
        assert (await objects.read_object_uri(uri))["content"] == b"owned-preflight-conflict"
        assert await asyncio.to_thread(database_rows, source) == pg_before
        assert await asyncio.to_thread(mysql_table_hashes, mysql_source, tables) == mysql_before
        await objects.delete_object_uri(uri)

        runner_conflict = runner_target / "runner_journal" / journal_path.name
        runner_conflict.parent.mkdir()
        runner_conflict.write_bytes(b"owned-runner-conflict")
        runner_rejected = await restore_cli("runner-conflict-preflight")
        assert runner_rejected.returncode == 1 and not runner_rejected.stdout.strip()
        assert b'"recovery_phase":"preflight.runner"' in runner_rejected.stderr
        assert await asyncio.to_thread(database_rows, target) == {}
        await asyncio.to_thread(validate_mysql_restore_target, mysql_target)
        assert not await binary_redis.exists(*keys)
        assert runner_conflict.read_bytes() == b"owned-runner-conflict"
        assert await objects.read_object_uri_if_exists(uri) is None
        runner_conflict.unlink()

        observed = await restore_cli("restore")
        assert observed.returncode == 0, (observed.stdout, observed.stderr)
        result = json.loads(observed.stdout)
        assert result["manifest_id"] == manifest.manifest_id
        assert result["stages"]["redis"] == {"created": 3, "expired": 0, "absent": 1}
        assert result["stages"]["objects"] == {"created": 1, "existing": 0}
        assert result["stages"]["runner"] == {"created": 1, "existing": 0}
        restored_journal = RunnerJournal(runner_target / "runner_journal" / journal_path.name,
            base_url="http://test", runner_id="manifest-runner")
        try:
            assert restored_journal.entries() == runner_entries
            assert restored_journal.pending_poll() == runner_poll
        finally:
            restored_journal.close()
        assert {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in runner_source_files} == runner_before
        assert await asyncio.to_thread(database_rows, target) == pg_before
        assert await asyncio.to_thread(mysql_table_hashes, mysql_target, tables) == mysql_before
        assert {name: (await binary_redis.dump(name), await binary_redis.pexpiretime(name)) for name in keys} == redis_before
        assert (await objects.read_object_uri(uri))["content"] == content
        pending = await queue.pending()
        assert [(row["message_id"], row["consumer"], row["times_delivered"]) for row in pending] == [
            (row["message_id"], row["consumer"], row["times_delivered"]) for row in pending_before]
        probe = await asyncio.to_thread(inspect_in_new_process, target, checkpoint_source, tmp_path)
        assert probe == {"messages_sha256": hashlib.sha256(json.dumps(
            messages_to_dict(native.values["messages"]), sort_keys=True, default=str).encode()).hexdigest(),
            "checkpoint_id": native.config["configurable"]["checkpoint_id"], "task_ids": [task.id for task in native.tasks]}

        restored = SimpleNamespace(**vars(h))
        restored.settings = target
        restored.store, restored.tasks, restored.sessions, restored.dispatcher = build_services(target, object(), h.resources)
        restored.jobs = ToolJobService(PostgresToolJobStore(target))
        restored.provider = DeepAgentCheckpointProvider(target)
        restored.effects = []
        build_runtime(restored)
        restored.sessions._runtime_service = restored.runtime
        restored.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
        generate = Model._generate

        def observe(model, *args, **kwargs):
            model_calls.append("model")
            return generate(model, *args, **kwargs)

        monkeypatch.setattr(Model, "_generate", observe)
        assert receipt(restored) == original_receipt and model_calls == [] and restored.effects == []
        recovered, = await queue.reclaim(consumer="restored-worker", min_idle_ms=1, count=1)
        assert recovered.message_id == message_id and recovered.payload == command
        await restored.dispatcher.handle_v2(recovered, worker_id="restored-worker")
        assert (await restored.tasks.get(a.task.id)).status == "completed"
        assert await queue.ack_owned(recovered, consumer="restored-worker") == 1
        assert await queue.pending() == []
        assert restored.effects == [("A", h.proposals["A"].job.id)] and model_calls == ["model"]
        assert receipt(restored) == original_receipt and receipt(restored, "A").applied_at is not None
        before_replay = await asyncio.to_thread(database_rows, target)
        await restored.dispatcher.handle_v2(recovered, worker_id="duplicate-after-restore")
        assert await asyncio.to_thread(database_rows, target) == before_replay
        assert restored.effects == [("A", h.proposals["A"].job.id)] and model_calls == ["model"]
        assert await asyncio.to_thread(database_rows, source) == pg_before
        assert await asyncio.to_thread(mysql_table_hashes, mysql_source, tables) == mysql_before
        assert (await restored.store.get_session(h.session_id)).metadata["pending_turn"] == {}
    finally:
        journal.close()
        if restored is not None:
            await restored.provider.close()
        await queue.close()
        try:
            await binary_redis.delete(*keys)
        finally:
            await binary_redis.aclose()
        try:
            if object_created:
                await objects.delete_object_uri(uri)
        finally:
            await objects.close()
