"""One manifest restore for the existing stopped production-process Harness.

Reuse the operator writers/CLI and the established UUID target lifecycle from
framework_backup_trial. This is test coordination, never a runtime scheduler
or evidence of deployment-wide producer quiescence.
"""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
from time import monotonic
from uuid import uuid4

from psycopg import sql
from redis.asyncio import Redis

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_hot_memory_store import RedisHotMemoryStore
from src.infrastructure.sqlalchemy_runtime import mysql_engine, mysql_raw_connection, postgres_engine
from src.runtime.framework_backup_manifest import (
    FrameworkBackupManifest, FrameworkBackupQuiescenceEvidence, audit_backup_manifest,
    verify_backup_manifest, write_backup_manifest,
)
from src.runtime.framework_backup_retention_audit import audit_backup_retention
from src.runtime.framework_consistent_backup import write_backup_closure, backup_object_references, backup_external_object_uris
from src.runtime.framework_database_backup_inventory import (
    backup_postgres_recovery_point, write_database_backup_inventory, backup_database_inventory_objects,
)
from src.runtime.framework_local_file_backup import backup_local_files
from src.runtime.framework_mysql_backup import backup_mysql_tables
from src.runtime.framework_redis_backup import backup_redis_keys
from src.schemas.runtime_binding import RuntimeCheckpointSource
from tests.framework_backup_trial import mysql_table_hashes
from tests.test_execution_worker_cli import child_environment
from tests.test_framework_postgres_backup import backup_cli_options, database_rows
from tests.postgres_test_database import create_postgres_test_database


def trial_redis_state(source, session_ids):
    """Only derived state of Sessions in this isolated database and its own agent counters."""
    database = source.database.postgres_database
    namespace = source.orchestration.resource_lease_namespace
    match = re.fullmatch(r"up_execution_cli_([0-9a-f]{16})", database)
    assert match and namespace == "qa:test:lease:" + match[1], "Unexpected trial namespace"
    return [*(RedisHotMemoryStore._key(sid, "events") for sid in sorted(set(session_ids))),
        namespace + ":quota:limits", namespace + ":fencing:agent"]


async def require_settled_trial(client, source):
    namespace = source.orchestration.resource_lease_namespace
    pending = await client.exists(*(namespace + ":" + key for key in (
        "lease:metadata", "lease:registry", "cleanup:inventory_deliveries")))
    usage = await client.hgetall(namespace + ":quota:usage")
    assert not pending and not any(int(value) for value in usage.values()), "Preserve unsettled trial state"


async def remove_trial_redis_state(client, source, session_ids):
    keys = trial_redis_state(source, session_ids)
    await require_settled_trial(client, source)
    removed = await client.delete(*keys)
    assert not await client.exists(*keys)
    return removed


@asynccontextmanager
async def restored_formal_manifest(settings, processes, directory: Path, *, producer_task_id,
    session_id, commands, mysql_tools, tables, redis_keys, objects, object_references, object_buckets=None,
    require_quiescence=False, require_retention_complete=False, before_restore=None,
    capture_recovery_point=None):
    assert all(child.poll() is not None for child, *_ in processes.children), "Stop owned producers before manifest backup"
    assert redis_keys and len(redis_keys) == len(set(redis_keys)) and all(
        key.startswith("qa:test:") or key == f"qa:session:{session_id}:events" for key in redis_keys
    ), "Manifest trial requires exact owned Redis keys"
    source = settings.model_copy(deep=True)
    source_env = processes.env
    def retain_capture(path, model, writer):
        if capture_recovery_point is None:
            return writer(path, model)
        raw = path.read_bytes()
        assert raw == model.model_dump_json(indent=2).encode("utf-8"), "Independent CLI reference bytes changed"
        return hashlib.sha256(raw).hexdigest()

    target = source.model_copy(deep=True)
    pg_name = "up_formal_restore_" + uuid4().hex[:16]
    mysql_name = "up_h12_mysql_" + uuid4().hex[:16]
    assert re.fullmatch(r"up_formal_restore_[0-9a-f]{16}", pg_name)
    assert re.fullmatch(r"up_h12_mysql_[0-9a-f]{16}", mysql_name)
    target.database.postgres_database, target.database.mysql_database = pg_name, mysql_name
    pg_created = mysql_created = restored = consumed = False
    evidence = {"scope": "one manifest; stopped owned API/Workers; native PG/MySQL, declared Redis, ledger RustFS objects",
        "source_database": source.database.postgres_database, "restored_database": pg_name}
    probe = Redis.from_url(source.database.redis_url, decode_responses=False)
    try:
        with postgres_connect(source) as conn, conn.cursor() as cur:
            if require_quiescence:
                stopped = [{"pid": child.pid, "returncode": child.poll(), "role": Path(out.name).stem}
                    for child, out, _ in processes.children]
                assert stopped and all(item["returncode"] is not None for item in stopped)
                cur.execute(f"SELECT count(*) AS active FROM {source.database.postgres_agent_task_table} "
                    "WHERE status IN ('claimed','running')")
                assert cur.fetchone()["active"] == 0, "Test source still has a physical task owner"
                observation = {"scope": "this UUID test only; parked approvals and pending deliveries retained",
                    "observed_at": datetime.now(timezone.utc).isoformat(), "stopped_children": stopped,
                    "active_execution_count": 0}
                raw = json.dumps(observation, sort_keys=True, indent=2).encode()
                (directory / "quiescence-observation.json").write_bytes(raw)
                observation_sha = hashlib.sha256(raw).hexdigest()
            cur.execute(f"SELECT runtime_binding AS binding,owner_epoch,task_id,attempt_id,worker_id "
                f"FROM {source.database.postgres_agent_task_table}_runtime WHERE task_id=%s", (producer_task_id,))
            row = cur.fetchone()
        assert row is not None
        checkpoint_source = RuntimeCheckpointSource.model_validate(dict(row))
        assert checkpoint_source.binding.session_id == session_id
        provider = DeepAgentCheckpointProvider(source)
        try:
            async with provider.open(source=checkpoint_source) as reader:
                checkpoint = await reader.aget_tuple({"configurable": {
                    "thread_id": checkpoint_source.binding.thread_id, "checkpoint_ns": ""}})
                assert checkpoint is not None
        finally:
            await provider.close()
        before = await asyncio.to_thread(database_rows, source)
        mysql_before = await asyncio.to_thread(mysql_table_hashes, source, tables)
        if capture_recovery_point is None:
            pg_reference, database_inventory, closure = await asyncio.to_thread(backup_postgres_recovery_point,
                source, directory / "postgres.dump", source=checkpoint_source, checkpoint_config=checkpoint.config,
                dump_command=commands[0])
            assert pg_reference.command_output.stdout == pg_reference.command_output.stderr == b""
        else:
            # The independent CLI writes its own original reference files and
            # retains stdout/stderr in the caller's process harness.
            pg_reference, database_inventory, closure = await capture_recovery_point(
                source, processes, directory, checkpoint_source, checkpoint.config)
        assert closure.schema_version == 5
        assert closure.postgres_snapshot_id == database_inventory.postgres_snapshot_id == pg_reference.snapshot_id
        local_files = tuple(item for item in database_inventory.local_file_references if item.status == "present")
        local_root = Path(source.storage.artifact_root_dir).resolve()
        # Deletion below belongs exclusively to this stopped UUID test. The
        # operator restore API itself never deletes/rebases source files.
        assert not local_files or all(directory.resolve() in Path(item.path).resolve().parents
            and local_root in Path(item.path).resolve().parents for item in local_files), "Formal local files must be test-owned"
        inventory_sha = retain_capture(directory / "database-inventory.json", database_inventory, write_database_backup_inventory)
        object_references = dict(object_references)
        for _, item in backup_object_references(database_inventory):
            declared = item.model_dump(mode="json")
            previous = object_references.setdefault(item.storage_uri, declared)
            assert previous == declared, "Formal declared object bytes differ from the original reference"
        assert set(backup_external_object_uris(database_inventory)) == set(object_references), "Formal object inventory must cover the actual closure"
        closure_sha = retain_capture(directory / "closure.json", closure, write_backup_closure)
        mysql_reference = await asyncio.to_thread(backup_mysql_tables, source, tables, directory / "mysql.sql",
            client_options=mysql_tools[2], dump_command=mysql_tools[0])
        assert mysql_reference.command_output.stdout == mysql_reference.command_output.stderr == b""
        assert session_id in database_inventory.session_ids
        derived = trial_redis_state(source, database_inventory.session_ids)
        redis_keys = list(dict.fromkeys([*redis_keys, *derived]))
        await require_settled_trial(probe, source)
        before_dump = {key: await probe.dump(key) for key in redis_keys}
        before_expiry = {key: await probe.pexpiretime(key) for key in redis_keys}
        redis_reference = await backup_redis_keys(probe, redis_keys, directory / "redis.zip")
        object_reference = await backup_database_inventory_objects(objects, database_inventory,
            directory / "objects.zip", bucket_names=object_buckets or (source.storage.rustfs_bucket,))
        local_reference = await backup_local_files(local_files, directory / "local.zip") if local_files else None
        local_fields = ({"local_file_archive": local_reference, "local_file_archive_file": "local.zip"}
            if local_reference is not None else {})
        manifest = FrameworkBackupManifest(schema_version=2, manifest_id=uuid4().hex, captured_at=datetime.now(timezone.utc),
            postgres=pg_reference, mysql=mysql_reference, redis=redis_reference, closure=closure,
            closure_file="closure.json", closure_sha256=closure_sha,
            object_archive=object_reference, object_archive_file="objects.zip",
            database_inventory=database_inventory, database_inventory_file="database-inventory.json",
            database_inventory_sha256=inventory_sha, **local_fields)
        if require_quiescence:
            quiescence = FrameworkBackupQuiescenceEvidence(evidence_id=observation_sha,
                observed_at=datetime.fromisoformat(observation["observed_at"]),
                components=tuple(sorted(manifest.required_quiescence_components())), method="deployment_probe")
            sidecar = directory / "quiescence.json"
            sidecar.write_text(quiescence.model_dump_json(indent=2), encoding="utf-8")
            manifest = FrameworkBackupManifest.model_validate({**manifest.model_dump(mode="json"),
                "schema_version": 3, "quiescence_evidence_file": sidecar.name,
                "quiescence_evidence_sha256": hashlib.sha256(sidecar.read_bytes()).hexdigest()})
        manifest_path = directory / "manifest.json"
        write_backup_manifest(manifest_path, manifest)
        assert verify_backup_manifest(manifest_path).model_dump(mode="json") == manifest.model_dump(mode="json")
        if require_quiescence:
            audit = audit_backup_manifest(manifest_path, require_quiescence=True)
            retention = audit_backup_retention(manifest_path)
            evidence.update(quiescence=audit.model_dump(mode="json"),
                quiescence_observation_sha256=observation_sha, retention=retention.model_dump(mode="json"))
        if before_restore is not None:
            await before_restore(manifest_path, target)

        with postgres_engine(source).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            assert conn.exec_driver_sql("SELECT 1 FROM pg_database WHERE datname=%s", (pg_name,)).first() is None
            create_postgres_test_database(conn, pg_name)
            pg_created = True
        with mysql_raw_connection(source) as conn, conn.cursor() as cur:
            cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s", (mysql_name,))
            assert cur.fetchone() is None
            cur.execute(f"CREATE DATABASE `{mysql_name}` CHARACTER SET utf8mb4")
            mysql_created = True
        # Only exact test-owned keys and verified original ledger URIs are
        # removed; databases are restored into new empty UUID targets.
        await require_settled_trial(probe, source)
        await probe.delete(*redis_keys)
        assert not await probe.exists(*redis_keys)
        for uri in object_references:
            await objects.delete_object_uri(uri)
        for item in local_files:
            path = Path(item.path)
            assert hashlib.sha256(path.read_bytes()).hexdigest() == item.sha256
            path.unlink()
            assert not path.exists()

        processes.env = child_environment(target)
        args = ["-m", "src.cli.framework_backup_restore", "--manifest", str(manifest_path),
            "--postgres-database", pg_name, "--mysql-database", mysql_name,
            "--mysql-client-options", mysql_tools[2], "--redis-database",
            str(probe.connection_pool.connection_kwargs.get("db", 0))]
        if require_quiescence:
            args.append("--require-quiescence")
        if require_retention_complete:
            args.append("--require-retention-complete")
        if local_reference is not None:
            args += ["--local-file-destination-root", str(local_root)]
        args += backup_cli_options("restore")
        child = processes.start("formal-manifest-restore", *args)
        assert await processes.wait(child, timeout=120) == 0, "Inspect formal-manifest-restore stdout/stderr"
        outcome = json.loads((directory / "formal-manifest-restore.stdout").read_bytes())
        assert outcome["manifest_id"] == manifest.manifest_id
        assert outcome["stages"]["redis"] == {"created": sum(value is not None for value in before_dump.values()),
            "expired": 0, "absent": sum(value is None for value in before_dump.values())}
        assert outcome["stages"]["objects"] == {"created": len(object_references), "existing": 0}
        if local_reference is not None:
            assert outcome["stages"]["local_files"] == {"created": len(local_files), "existing": 0}
            for item in local_files:
                content = Path(item.path).read_bytes()
                assert (hashlib.sha256(content).hexdigest(), len(content)) == (item.sha256, item.size_bytes)
        after = await asyncio.to_thread(database_rows, target)
        mysql_after = await asyncio.to_thread(mysql_table_hashes, target, tables)
        assert after == before and mysql_after == mysql_before
        assert {key: await probe.dump(key) for key in redis_keys} == before_dump
        assert {key: await probe.pexpiretime(key) for key in redis_keys} == before_expiry
        for uri, reference in object_references.items():
            content = (await objects.read_object_uri(uri))["content"]
            assert len(content) == reference["size_bytes"] and hashlib.sha256(content).hexdigest() == reference["sha256"]
        assert await asyncio.to_thread(database_rows, source) == before
        assert await asyncio.to_thread(mysql_table_hashes, source, tables) == mysql_before
        evidence.update(manifest_id=manifest.manifest_id, manifest_file=manifest_path.name, manifest_schema_version=manifest.schema_version,
            require_retention_complete=require_retention_complete,
            manifest_sha256=hashlib.sha256(manifest_path.read_bytes()).hexdigest(),
            manifest_restore_cli=outcome, original_tables=before, restored_tables=after,
            original_producers_stopped=True, closure=closure.model_dump(mode="json"),
            mysql_restore={"original_tables": mysql_before, "restored_tables": mysql_after},
            redis_restore=outcome["stages"]["redis"], object_restore=outcome["stages"]["objects"],
            object_archive=object_reference.model_dump(mode="json"))
        if local_reference is not None:
            evidence.update(local_file_restore=outcome["stages"]["local_files"],
                local_file_archive=local_reference.model_dump(mode="json"),
                local_files=[item.model_dump(mode="json") for item in local_files])
        settings.database.postgres_database, settings.database.mysql_database = pg_name, mysql_name
        processes.env = child_environment(settings)
        restored = True
        yield evidence
        consumed = True
    finally:
        try:
            await processes.close()
            if restored:
                evidence["final_restored_tables"] = await asyncio.to_thread(database_rows, target)
                evidence["source_unchanged_after_target_consumption"] = await asyncio.to_thread(database_rows, source) == before
                evidence["mysql_restore"]["source_unchanged_after_target_consumption"] = (
                    await asyncio.to_thread(mysql_table_hashes, source, tables) == mysql_before)
                assert evidence["source_unchanged_after_target_consumption"]
                assert evidence["mysql_restore"]["source_unchanged_after_target_consumption"]
            if consumed:
                # The restored API can create extra Sessions for report history.
                # Preserve their Redis evidence when consumption fails.
                with postgres_connect(target) as conn, conn.cursor() as cur:
                    cur.execute(sql.SQL("SELECT id FROM {}").format(sql.Identifier(target.database.postgres_session_table)))
                    sessions = set(database_inventory.session_ids) | {str(row["id"]) for row in cur.fetchall()}
                evidence["redis_trial_state"] = {"source_sessions": len(database_inventory.session_ids),
                    "all_sessions": len(sessions), "removed": await remove_trial_redis_state(probe, source, sessions)}
        finally:
            settings.database.postgres_database = source.database.postgres_database
            settings.database.mysql_database = source.database.mysql_database
            processes.env = source_env
            await probe.aclose()
            if mysql_created:
                mysql_engine(target).dispose()
                with mysql_raw_connection(source) as conn, conn.cursor() as cur:
                    cur.execute("SELECT COUNT(*) AS total FROM information_schema.PROCESSLIST WHERE DB=%s", (mysql_name,))
                    assert cur.fetchone()["total"] == 0
                    cur.execute(f"DROP DATABASE `{mysql_name}`")
                    cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s", (mysql_name,))
                    assert cur.fetchone() is None
                evidence["mysql_restore_target_removed_after_no_connections"] = True
            if pg_created:
                postgres_engine(target).dispose()
                with postgres_engine(source).connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
                    deadline = monotonic() + 5
                    while True:
                        active = conn.exec_driver_sql("SELECT pid FROM pg_stat_activity WHERE datname=%s", (pg_name,)).all()
                        if not active or monotonic() >= deadline:
                            break
                        await asyncio.sleep(.05)
                    assert not active, "Owned manifest target still has active PostgreSQL connections"
                    conn.exec_driver_sql(f'DROP DATABASE "{pg_name}"')
                    assert conn.exec_driver_sql("SELECT 1 FROM pg_database WHERE datname=%s", (pg_name,)).first() is None
                evidence["owned_target_removed_after_no_connections"] = True
            (directory / "manifest-restore-evidence.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
