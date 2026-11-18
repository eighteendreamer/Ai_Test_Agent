"""Restore the installed release and original pending main/CLI approval."""
from contextlib import AsyncExitStack, asynccontextmanager
import hashlib
import json
import shutil

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_consistent_backup import backup_external_object_uris, backup_object_references
from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory
from src.schemas.framework_release import FrameworkReleaseReference
from tests.framework_manifest_trial import restored_formal_manifest
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_main,
)
from tests.test_execution_worker_cli import child_environment, isolated_runtime, wait_api
from tests.test_framework_installed_approval import (
    ReleaseProcesses, build_installed_release_pair, pytestmark,
)
from tests.test_framework_installed_lifecycle import installed_releases
from tests.test_framework_mysql_backup import mysql_tools
from tests.test_framework_postgres_backup import postgres_commands


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_independent_manifest_restore_continues_original_pending_approval(
        tmp_path, installed_releases, postgres_commands, mysql_tools, decision):
    evidence, material, pythons, prefixes = installed_releases
    store, references, sources = await build_installed_release_pair(tmp_path, installed_releases)
    reference, source = references[1], sources[1]
    recovered_source = tmp_path / "recovered-source"
    observed = []
    ports = {}

    def process_factory(directory, settings):
        return ReleaseProcesses(directory, settings, python=pythons[1],
            source=source, store=store, reference=reference)

    @asynccontextmanager
    async def runtime(directory):
        async with isolated_runtime(directory, processes_factory=process_factory) as current:
            settings, processes, queue, objects, owned = current
            async with AsyncExitStack() as stack:
                ports.update(stack=stack, queue=queue, objects=objects, owned=owned)
                yield current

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
        restored = await ports["stack"].enter_async_context(restored_formal_manifest(
            settings, processes, tmp_path, producer_task_id=original_task["id"],
            session_id=binding["session_id"], commands=postgres_commands, mysql_tools=mysql_tools,
            tables=tables, redis_keys=keys, objects=ports["objects"], object_references=object_references,
            object_buckets=(settings.storage.rustfs_bucket, settings.storage.rustfs_upload_safe_bucket)))
        returned = await ports["queue"].pending()
        assert len(returned) == 1
        for field in ("message_id", "consumer", "times_delivered"):
            assert returned[0][field] == pending[0][field]
        settings.deep_agents.new_turns_enabled = False
        settings.deep_agents.message_submission_policy = None
        settings.deep_agents.controlled_case_submission_policy = None
        processes.env = child_environment(settings)
        api = processes.start("sdk-main-api-restored", "-m", "uvicorn", "src.main:app",
            "--host", "127.0.0.1", "--port", str(client.base_url.port))
        await wait_api(client, api)
        detail = await client.get("/runs/" + waiting["run_id"])
        assert detail.status_code == 200 and detail.json() == original_detail
        observed.append(restored)

    await run_main(tmp_path, (store, source, FrameworkReleaseReference.model_validate(reference)),
        decision, "openai_chat_completions", runtime_factory=runtime, approval_wait_probe=restore_waiting)
    restored, = observed
    assert restored["source_unchanged_after_target_consumption"]
    assert restored["mysql_restore"]["source_unchanged_after_target_consumption"]
    assert restored["owned_target_removed_after_no_connections"]
    assert restored["mysql_restore_target_removed_after_no_connections"]
    assert restored["original_tables"] == restored["restored_tables"]
    assert restored["mysql_restore"]["original_tables"] == restored["mysql_restore"]["restored_tables"]
    assert restored["object_restore"]["created"] > 0
    proofs = {path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in tmp_path.glob("*.release.json")}
    assert len(proofs) == 10
    before_recovery = {name + ".release.json" for name in (
        "sdk-main-api", "sdk-run-admission", "sdk-v2-0", "restore-source")}
    for name, proof in proofs.items():
        assert proof["prefix"] == str(prefixes[1]) and proof["release_reference"] == reference
        assert proof["source_root"] == str(source if name in before_recovery else recovered_source)
        assert proof["dependency_count"] == len(material["observations"][1]["dependencies"])
        assert proof["anthropic_config_empty"]
    (tmp_path / "installed-manifest-result.json").write_text(json.dumps({
        "decision": decision, "reference": reference, "installation_evidence": str(evidence),
        "processes": proofs, "manifest_id": restored["manifest_id"],
        "retained_release_sha256": hashlib.sha256(
            (tmp_path / "backup" / (reference["archive_sha256"] + ".zip")).read_bytes()).hexdigest(),
        "scope": "independent release, four-store manifest and original main/CLI approval; controlled SDK"},
        indent=2), encoding="utf-8")
