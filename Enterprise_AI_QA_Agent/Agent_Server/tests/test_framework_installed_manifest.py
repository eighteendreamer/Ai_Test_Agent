"""Restore the installed release and original pending main/CLI approval."""
from contextlib import AsyncExitStack, asynccontextmanager
import hashlib
import json
import os
import shutil

import pytest
from redis.asyncio import Redis

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from src.runtime.framework_consistent_backup import backup_external_object_uris, backup_object_references
from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory
from src.schemas.framework_release import FrameworkReleaseReference
from tests.framework_manifest_trial import restored_formal_manifest
from tests.framework_backup_trial import mysql_table_hashes
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_main,
)
from tests.test_execution_worker_cli import child_environment, isolated_runtime, wait_api
from tests.test_framework_installed_approval import (
    ReleaseProcesses, build_installed_release_pair, pytestmark,
)
from tests.test_framework_installed_lifecycle import installed_releases
from tests.test_framework_mysql_backup import mysql_tools
from tests.test_framework_postgres_backup import database_rows, postgres_commands


@pytest.mark.asyncio
@pytest.mark.parametrize("recovery_gate", ["legacy", "quiescence", "retention"])
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_independent_manifest_restore_continues_original_pending_approval(
        tmp_path, installed_releases, postgres_commands, mysql_tools, decision, recovery_gate,
        transport="openai_chat_completions",runtime_factory=isolated_runtime,submission_deadline_seconds=300,
        capture_recovery_point=None,after_main_probe=None,extra_process_names=(),restored_runtime_factory=None):
    evidence, material, pythons, prefixes = installed_releases
    store, references, sources = await build_installed_release_pair(tmp_path, installed_releases)
    reference, source = references[1], sources[1]
    recovered_source = tmp_path / "recovered-source"
    observed = []
    ports = {}
    requires_quiescence = recovery_gate != "legacy"
    requires_retention = recovery_gate == "retention"

    def process_factory(directory, settings):
        return ReleaseProcesses(directory, settings, python=pythons[1],
            source=source, store=store, reference=reference)

    @asynccontextmanager
    async def runtime(directory):
        async with runtime_factory(directory, processes_factory=process_factory) as current:
            settings, processes, queue, objects, owned = current
            async with AsyncExitStack() as stack:
                ports.update(stack=stack, queue=queue, objects=objects, owned=owned)
                yield current
                if after_main_probe is not None:
                    await after_main_probe(settings,processes)

    async def restore_waiting(client, settings, processes, waiting):
        response = await client.get("/runs/" + waiting["run_id"])
        assert response.status_code == 200
        original_detail = response.json()
        await processes.close()
        assert all(child.poll() is not None for child, *_ in processes.children)
        with postgres_connect(settings) as connection, connection.cursor() as cursor:
            cursor.execute(f"SELECT id,runtime_binding FROM {settings.database.postgres_agent_task_table} "
                "WHERE run_item_id=%s AND operation='case_execute'", (waiting["id"],))
            original_task, = cursor.fetchall()
        binding = original_task["runtime_binding"]
        assert binding["release_reference"] == reference

        async def command(label, module, *args, expected=0):
            child = processes.start(label, "-m", module, *args)
            assert await processes.wait(child, timeout=120) == expected
            stdout = (tmp_path / (label + ".stdout")).read_text(encoding="utf-8")
            stderr = (tmp_path / (label + ".stderr")).read_text(encoding="utf-8")
            return stdout, stderr

        if requires_retention:
            originals = database_rows(settings)
            maintenance_args = ("--postgres-database", settings.database.postgres_database, "--scope", "all")
            preview, _ = await command("evidence-preview", "src.cli.initialize_framework_evidence", *maintenance_args)
            preview = json.loads(preview)
            assert preview["execute"] is False and preview["status"] == "inspected"
            assert len(preview["before"]) == 6 and not any(preview["before"].values())
            assert preview["before"] == preview["after"]
            assert database_rows(settings) == originals
            initialized, _ = await command("evidence-initialize", "src.cli.initialize_framework_evidence",
                *maintenance_args, "--execute")
            initialized = json.loads(initialized)
            assert initialized["execute"] is True and initialized["status"] == "initialized"
            assert initialized["before"] == preview["before"] and all(initialized["after"].values())
            after = database_rows(settings)
            assert {name: after[name] for name in originals} == originals
            added = set(after) - set(originals)
            assert len(added) == 6 and all(after[name][0] == 0 for name in added)
            (tmp_path / "maintenance-result.json").write_text(json.dumps({
                "preview": preview, "initialization": initialized, "new_empty_tables": sorted(added),
                "original_tables_unchanged": True, "original_tables": originals}, indent=2), encoding="utf-8")

        inventory = await capture_database_backup_inventory(settings)
        object_references = {item.storage_uri: item.model_dump(mode="json")
            for _, item in backup_object_references(inventory)}
        assert set(backup_external_object_uris(inventory)) == set(object_references)
        assert object_references
        for uri, item in object_references.items():
            content = (await ports["objects"].read_object_uri(uri))["content"]
            assert (len(content), hashlib.sha256(content).hexdigest()) == (item["size_bytes"], item["sha256"])
            ports["owned"].append(uri)

        # This archive was just created by this test. Keep its immutable bytes
        # as the retained code backup, then restore its live store entry.
        backup = tmp_path / "backup"
        backup.mkdir()
        archive = store / (reference["archive_sha256"] + ".zip")
        retained = backup / archive.name
        shutil.copyfile(archive, retained)
        assert hashlib.sha256(retained.read_bytes()).hexdigest() == reference["archive_sha256"]
        archive.unlink()
        assert not archive.exists()
        shutil.copyfile(retained, archive)
        reference_path = tmp_path / "main-release.json"
        child = processes.start("restore-source", "-m", "src.cli.framework_release_archive",
            "restore", "--store", str(store), "--reference", str(reference_path),
            "--destination", str(recovered_source))
        assert await processes.wait(child, timeout=120) == 0
        restored_release = json.loads((tmp_path / "restore-source.stdout").read_bytes())
        assert restored_release["source_revision"] == reference["source_revision"]
        processes.source = recovered_source
        processes.source_root = recovered_source / "Agent_Server"
        child = processes.start("verify-restored-source", "-m", "src.cli.framework_release_archive",
            "verify-installed", "--project", str(recovered_source), "--store", str(store),
            "--reference", str(reference_path))
        assert await processes.wait(child, timeout=120) == 0
        verified = json.loads((tmp_path / "verify-restored-source.stdout").read_bytes())
        assert verified["installed_source_verified"] is True
        assert verified["source_revision"] == reference["source_revision"]
        assert verified["archive_sha256"] == reference["archive_sha256"]

        streams = [ports["queue"].stream, settings.orchestration.agent_task_v2_stream,
            settings.orchestration.agent_task_stream, *settings.orchestration.redis_task_outbox_streams.split(",")]
        keys = [key for stream in streams for key in (stream, stream + ":dead_letter")]
        keys.append("qa:session:" + binding["session_id"] + ":events")
        tables = [getattr(settings.database, name) for name in ("llm_model_table", "email_config_table",
            "channel_config_table", "sponsor_config_table", "application_config_table")]
        pending = await ports["queue"].pending()
        assert len(pending) == 1

        async def strict_gate_probe(manifest_path, target):
            originals = database_rows(settings)
            mysql_originals = mysql_table_hashes(settings, tables)

            def empty_targets():
                with postgres_connect(settings) as connection, connection.cursor() as cursor:
                    cursor.execute("SELECT 1 FROM pg_database WHERE datname=%s",
                        (target.database.postgres_database,))
                    assert cursor.fetchone() is None
                with mysql_raw_connection(settings) as connection, connection.cursor() as cursor:
                    cursor.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s",
                        (target.database.mysql_database,))
                    assert cursor.fetchone() is None

            empty_targets()
            async with Redis.from_url(settings.database.redis_url) as redis:
                dumped = {key: await redis.dump(key) for key in keys}
                verified, _ = await command("strict-manifest-verify", "src.cli.framework_backup_manifest_verify",
                    "--manifest", str(manifest_path), "--require-quiescence")
                assert json.loads(verified)["quiescence_status"] == "attested"
                audited, _ = await command("strict-retention-audit", "src.cli.framework_backup_retention_audit",
                    "--manifest", str(manifest_path))
                retention = json.loads(audited)
                assert retention["status"] == ("complete" if requires_retention else "incomplete")
                assert set(retention["issues"]) == (set() if requires_retention else {
                    "resource_cleanup_activity_unavailable",
                    "resource_cleanup_query_activity_unavailable", "memory_activity_unavailable"})
                assert original_task["id"] in retention["preservation_task_ids"]
                assert waiting["approval_id"] in retention["preservation_approval_ids"]
                deployment_args = ("--project", str(recovered_source), "--release-store", str(store),
                    "--release-reference", str(reference_path), "--backup-manifest", str(manifest_path))
                if requires_retention:
                    deployment_args += ("--require-retention-complete",)
                accepted, _ = await command("strict-deployment-preflight", "src.cli.framework_deployment_preflight",
                    *deployment_args)
                assert json.loads(accepted)["quiescence_status"] == "attested"
                if requires_retention:
                    assert json.loads(accepted)["backup_manifest_id"] == retention["manifest_id"]
                    assert retention["resource_cleanup_activity_captured"]
                    assert retention["resource_cleanup_query_activity_captured"]
                    assert retention["memory_activity_captured"]
                else:
                    rejected, error = await command("incomplete-retention-deployment", "src.cli.framework_deployment_preflight",
                        *deployment_args, "--require-retention-complete", expected=1)
                    assert not rejected.strip()
                    assert "framework_deployment_preflight_failed error_type=ValueError" in error
                    processes.env = child_environment(target)
                    restore_args = ["--manifest", str(manifest_path),
                        "--postgres-database", target.database.postgres_database,
                        "--mysql-database", target.database.mysql_database, "--mysql-client-options", mysql_tools[2],
                        "--redis-database", str(redis.connection_pool.connection_kwargs.get("db", 0)),
                        "--require-quiescence", "--require-retention-complete"]
                    for variable, option in (("FRAMEWORK_BACKUP_POSTGRES_CONTAINER", "--postgres-docker-container"),
                        ("FRAMEWORK_BACKUP_MYSQL_CONTAINER", "--mysql-docker-container")):
                        if os.getenv(variable):
                            restore_args += [option, os.environ[variable]]
                    rejected, error = await command("incomplete-retention-restore", "src.cli.framework_backup_restore",
                        *restore_args, expected=1)
                    assert not rejected.strip()
                    assert "framework_backup_restore_failed error_type=ValueError" in error
                    assert "recovery_phase" not in error, "Retention rejection reached target restore preflight"
                empty_targets()
                assert {key: await redis.dump(key) for key in keys} == dumped
            assert database_rows(settings) == originals and mysql_table_hashes(settings, tables) == mysql_originals
            for uri, item in object_references.items():
                content = (await ports["objects"].read_object_uri(uri))["content"]
                assert (len(content), hashlib.sha256(content).hexdigest()) == (item["size_bytes"], item["sha256"])
            (tmp_path / "strict-gate-result.json").write_text(json.dumps({
                "scope": "test-owned stopped producers; captured retention dependencies only",
                "retention": retention, "strict_deployment_accepted": requires_retention,
                "strict_deployment_rejected": not requires_retention, "strict_restore_rejected": not requires_retention,
                "targets_absent_before_restore": True, "source_stores_unchanged": True,
                **({"targets_absent_after_rejection": True} if not requires_retention else {})},
                indent=2), encoding="utf-8")

        restored = await ports["stack"].enter_async_context(restored_formal_manifest(
            settings, processes, tmp_path, producer_task_id=original_task["id"],
            session_id=binding["session_id"], commands=postgres_commands, mysql_tools=mysql_tools,
            tables=tables, redis_keys=keys, objects=ports["objects"], object_references=object_references,
            object_buckets=(settings.storage.rustfs_bucket, settings.storage.rustfs_upload_safe_bucket),
            require_quiescence=requires_quiescence, require_retention_complete=requires_retention,
            before_restore=strict_gate_probe if requires_quiescence else None,
            capture_recovery_point=capture_recovery_point))
        returned = await ports["queue"].pending()
        assert len(returned) == 1
        for field in ("message_id", "consumer", "times_delivered"):
            assert returned[0][field] == pending[0][field]
        settings.deep_agents.new_turns_enabled = False
        settings.deep_agents.message_submission_policy = None
        settings.deep_agents.controlled_case_submission_policy = None
        runtime_settings = settings
        if restored_runtime_factory is not None:
            runtime_settings = await ports["stack"].enter_async_context(restored_runtime_factory(settings, processes))
        processes.env = child_environment(runtime_settings)
        api = processes.start("sdk-main-api-restored", "-m", "uvicorn", "src.main:app",
            "--host", "127.0.0.1", "--port", str(client.base_url.port))
        await wait_api(client, api)
        detail = await client.get("/runs/" + waiting["run_id"])
        assert detail.status_code == 200 and detail.json() == original_detail
        observed.append(restored)

    await run_main(tmp_path, (store, source, FrameworkReleaseReference.model_validate(reference)),
        decision, transport, runtime_factory=runtime, approval_wait_probe=restore_waiting,
        submission_deadline_seconds=submission_deadline_seconds)
    restored, = observed
    assert restored["source_unchanged_after_target_consumption"]
    assert restored["mysql_restore"]["source_unchanged_after_target_consumption"]
    assert restored["owned_target_removed_after_no_connections"]
    assert restored["mysql_restore_target_removed_after_no_connections"]
    assert restored["original_tables"] == restored["restored_tables"]
    assert restored["mysql_restore"]["original_tables"] == restored["mysql_restore"]["restored_tables"]
    assert restored["object_restore"]["created"] > 0
    assert restored["require_retention_complete"] is requires_retention
    assert restored["manifest_schema_version"] == (3 if requires_quiescence else 2)
    if requires_quiescence:
        assert restored["quiescence"]["quiescence_status"] == "attested"
        assert restored["retention"]["status"] == ("complete" if requires_retention else "incomplete")
    proofs = {path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in tmp_path.glob("*.release.json")}
    assert len(proofs) == (15 if requires_quiescence else 10)+len(extra_process_names)
    assert {name+".release.json" for name in extra_process_names} <= proofs.keys()
    before_recovery = {name + ".release.json" for name in (
        "sdk-main-api", "sdk-run-admission", "sdk-v2-0", "restore-source", "evidence-preview", "evidence-initialize")}
    for name, proof in proofs.items():
        assert proof["prefix"] == str(prefixes[1]) and proof["release_reference"] == reference
        assert proof["source_root"] == str(source if name in before_recovery else recovered_source)
        assert proof["dependency_count"] == len(material["observations"][1]["dependencies"])
        assert proof["anthropic_config_empty"]
    (tmp_path / "installed-manifest-result.json").write_text(json.dumps({
        "decision": decision, "recovery_gate": recovery_gate, "transport": transport,
        "reference": reference, "installation_evidence": str(evidence),
        "processes": proofs, "manifest_id": restored["manifest_id"],
        "retained_release_sha256": hashlib.sha256(
            (tmp_path / "backup" / (reference["archive_sha256"] + ".zip")).read_bytes()).hexdigest(),
        "scope": "independent release, four-store manifest and original main/CLI approval; controlled SDK"},
        indent=2), encoding="utf-8")
