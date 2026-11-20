"""Original formal approvals and terminal results on restricted restored stores."""
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
from urllib.parse import urlsplit
import zipfile

import pytest
from redis.exceptions import NoPermissionError

from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_backup_manifest import verify_backup_manifest
from src.schemas.framework_release import FrameworkReleaseReference
from tests import test_controlled_case_execution_cli as formal
from tests.test_all_stores_restricted_sdk import restricted_redis_runtime
from tests.redis_runtime_acl import METRICS_COMMANDS, scoped_redis_runtime
from tests.test_all_stores_restricted_manifest import read_database_identities
from tests.test_execution_worker_cli import Processes, isolated_runtime
from tests.test_framework_installed_approval import ReleaseProcesses, build_installed_release_pair
from tests.test_framework_mysql_backup import mysql_tools
from tests.test_framework_postgres_backup import database_rows, postgres_commands
from tests.test_preinitialized_full_runtime import (
    COMPONENTS, assert_mysql_runtime_originals, database_facts, mysql_database_facts, preinitialized_runtime_identity,
    test_exact_preinitialized_release_runs_main_and_both_v2_worker_entries as run_prepared_entries,
)
from tests.test_rustfs_installed_sdk import scoped_installed_releases
from tests.test_rustfs_scoped_runtime import scoped_storage


pytestmark = pytest.mark.skipif(any(os.getenv(name) != "1" for name in (
    "RUN_OFFLINE_RELEASE_INSTALL", "RUN_LIVE_EXECUTION_CLI_TESTS", "RUN_LIVE_RUSTFS_TESTS")),
    reason="requires original fixed installs and authorized existing four-store/backup services")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", [
    "database_restore", "completed_database_restore", "redis_database_restore", "mysql_redis_database_restore",
])
async def test_independent_formal_pg_restore_continues_pending_approval_with_restricted_consumers(
    tmp_path, scoped_installed_releases, postgres_commands, request, boundary,
    *, source_identity="maintenance",
):
    assert source_identity in {"maintenance", "restricted"}
    installation, material, pythons, prefixes = scoped_installed_releases
    store, references, sources = await build_installed_release_pair(tmp_path, scoped_installed_releases)
    reference, source = references[1], sources[1]
    observed, secrets = {}, []
    source_context = isolated_runtime
    async with scoped_storage(tmp_path, runtime_uploads=True,
        object_patterns=("framework-models/*",)) as (service, admin, bucket):

        @asynccontextmanager
        async def runtime_factory(directory, *, redis_url):
            def processes_factory(path, settings):
                return ReleaseProcesses(path, settings, python=pythons[1], source=source,
                    store=store, reference=reference)
            async with source_context(directory, redis_url=redis_url, processes_factory=processes_factory) as values:
                settings = values[0]
                settings.storage = service._settings.storage.model_copy(update={
                    "artifact_root_dir": settings.storage.artifact_root_dir})
                observed["source_database"] = settings.database.postgres_database
                observed["source_mysql_database"] = settings.database.mysql_database
                observed["source_postgres_user"] = settings.database.postgres_user
                observed["source_mysql_user"] = settings.database.mysql_user
                yield values
                # Validate while the original fixture still owns its model objects.
                evidence = json.loads((tmp_path / "formal-cli-evidence.json").read_bytes())
                restore_file = ("manifest-restore-evidence.json" if boundary == "mysql_redis_database_restore"
                    else "database-restore-evidence.json")
                restored = json.loads((tmp_path / restore_file).read_bytes())
                databases = json.loads((tmp_path / "restricted-restored-formal-databases.json").read_bytes())
                structure = lambda facts: {name: {key: value for key, value in item.items()
                    if key != "rows_sha256"} for name, item in facts.items()}
                assert structure(databases["postgres_before"]) == structure(databases["postgres_after"])
                migrations = next(name for name in databases["postgres_before"]
                    if name.endswith(".checkpoint_migrations"))
                assert databases["postgres_before"][migrations] == databases["postgres_after"][migrations]
                assert databases["mysql_after"] == databases["mysql_before"]
                assert databases["final_runs"] == [{"status": "completed"}]
                item, = databases["final_items"]
                assert item["status"] == "passed" and item["result_id"]
                assert restored["original_tables"] == restored["restored_tables"]
                assert restored["original_producers_stopped"] and restored["source_unchanged_after_target_consumption"]
                assert restored["owned_target_removed_after_no_connections"]
                assert restored["source_database"] == observed["source_database"] != restored["restored_database"]
                assert restored["restored_database"] == observed["restored_postgres"]["database"]
                assert evidence["boundary"] == boundary and evidence["lost_task_id"] is None
                assert len(evidence["model_calls"]) == 5 and len(evidence["model_ledger"]) == 4
                assert all(row["phase"] == "completed" for row in evidence["model_ledger"])
                assert [row[0] for row in evidence["tool_effects"]] == ["POST", "GET", "DELETE"]
                assert evidence["terminal_replay_additional_model_calls"] == evidence["terminal_replay_additional_effects"] == 0
                if boundary == "completed_database_restore":
                    assert restored["model_calls_at_restore"] == 5 and restored["existing_tool_effects"] == 3
                    assert restored["object_restore"] == {"created": 16, "existing": 0}
                    assert restored["object_archive"]["object_count"] == 16
                    assert restored["original_model_objects"] == evidence["verified_model_objects"]
                    assert restored["result_id"] == evidence["result_id"] == item["result_id"]
                    assert restored["original_tasks_sha256"] == evidence["terminal_tasks_sha256"]
                    assert restored["original_session_sha256"]
                    assert databases["initial_target_tables"] == databases["final_target_tables"]
                else:
                    assert restored["model_calls_at_restore"] == 4 and restored["existing_tool_effects"] == 2
                    assert len(restored["verified_original_model_objects"]) == 12
                    if boundary == "mysql_redis_database_restore":
                        manifest_path = tmp_path / restored["manifest_file"]
                        manifest = verify_backup_manifest(manifest_path)
                        assert manifest.schema_version == restored["manifest_schema_version"] == 2
                        assert manifest.manifest_id == restored["manifest_id"]
                        assert hashlib.sha256(manifest_path.read_bytes()).hexdigest() == restored["manifest_sha256"]
                        assert manifest.closure.model_dump(mode="json") == restored["closure"]
                        assert restored["manifest_restore_cli"]["manifest_id"] == manifest.manifest_id
                        assert restored["mysql_restore"]["original_tables"] == restored["mysql_restore"]["restored_tables"]
                        assert restored["mysql_restore"]["source_unchanged_after_target_consumption"]
                        assert restored["mysql_restore_target_removed_after_no_connections"]
                        assert observed["source_mysql_database"] != observed["restored_mysql"]["database"]
                        assert restored["object_restore"] == {"created": 13, "existing": 0}
                        assert manifest.object_archive.model_dump(mode="json") == restored["object_archive"]
                        assert manifest.object_archive.object_count == 13
                        assert restored["local_file_restore"] == {"created": 1, "existing": 0}
                        assert manifest.local_file_archive.model_dump(mode="json") == restored["local_file_archive"]
                        local, = restored["local_files"]
                        content = Path(local["path"]).read_bytes()
                        assert len(content) == local["size_bytes"] and hashlib.sha256(content).hexdigest() == local["sha256"]
                        assert restored["local_artifact_download"] == {"status_code": 200, "original_path_equal": True,
                            "sha256": local["sha256"], "size_bytes": local["size_bytes"]}
                    if boundary in {"redis_database_restore", "mysql_redis_database_restore"}:
                        archive = (tmp_path / manifest.redis_file if boundary == "mysql_redis_database_restore"
                            else tmp_path / "private-formal-redis.zip")
                        redis_reference = (manifest.redis.model_dump(mode="json") if boundary == "mysql_redis_database_restore"
                            else restored["redis_archive"])
                        assert archive.stat().st_size == redis_reference["size_bytes"]
                        assert hashlib.sha256(archive.read_bytes()).hexdigest() == redis_reference["archive_sha256"]
                        with zipfile.ZipFile(archive) as saved:
                            redis_manifest = json.loads(saved.read("manifest.json"))
                            assert redis_manifest["schema_version"] == redis_reference["schema_version"] == 1
                            assert len(redis_manifest["keys"]) == redis_reference["key_count"]
                            if boundary == "redis_database_restore":
                                assert {row["key"]: {"sha256": row["sha256"], "expire_at_ms": row["expire_at_ms"]}
                                    for row in redis_manifest["keys"]} == restored["original_redis_keys"]
                            existing = [row for row in redis_manifest["keys"] if row["sha256"] is not None]
                            assert restored["redis_restore"] == {"created": len(existing), "expired": 0,
                                "absent": len(redis_manifest["keys"]) - len(existing)}
                            for row in existing:
                                content = saved.read("values/" + row["sha256"])
                                assert len(content) == row["size_bytes"]
                                assert hashlib.sha256(content).hexdigest() == row["sha256"]
                        if boundary == "redis_database_restore":
                            delivery = restored["original_run_delivery"]
                            assert delivery["message_id"] and delivery["consumer"] and delivery["times_delivered"] >= 1
                assert len(evidence["verified_model_objects"]) == 16
                for item in evidence["verified_model_objects"]:
                    assert item["storage_uri"].startswith("rustfs://" + bucket + "/framework-models/")
                    content = (await service.read_object_uri(item["storage_uri"]))["content"]
                    assert len(content) == item["size_bytes"] and hashlib.sha256(content).hexdigest() == item["sha256"]
                safe = admin.list_objects_v2(Bucket=service._settings.storage.rustfs_upload_safe_bucket).get("Contents", [])
                assert len(safe) == 1 and safe[0]["Key"].startswith("api-docs/") and "/safe/" in safe[0]["Key"]
                response = admin.get_object(Bucket=service._settings.storage.rustfs_upload_safe_bucket, Key=safe[0]["Key"])
                try:
                    assert response["Body"].read() == (tmp_path / "formal-case-source.md").read_bytes()
                finally:
                    response["Body"].close()
                for name in (service._settings.storage.rustfs_upload_temp_bucket,
                        service._settings.storage.rustfs_upload_quarantine_bucket):
                    assert admin.list_objects_v2(Bucket=name).get("KeyCount", 0) == 0
                source_names = {"formal-case-api", "formal-case-run-worker", *["formal-case-v2-" + str(i) for i in range(3)]}
                if boundary == "mysql_redis_database_restore":
                    source_names.add("formal-manifest-restore")
                restored_names = {"formal-case-terminal-replay-0", "formal-case-terminal-replay-1", "formal-run-terminal-replay"}
                if boundary == "completed_database_restore":
                    source_names |= {"formal-case-v2-3", "formal-run-deferred-terminal"}
                    restored_names.add("formal-restored-completed-api")
                    for name in restored_names:
                        log = (tmp_path / (name + ".stderr")).read_text(encoding="utf-8")
                        assert "framework_model_request_started" not in log
                else:
                    restored_names |= {"formal-restored-api", "formal-case-v2-3", "formal-run-deferred-terminal"}
                proofs = {path.stem.removesuffix(".release"): json.loads(path.read_bytes())
                    for path in tmp_path.glob("*.release.json")}
                assert set(proofs) == source_names | restored_names
                for name, proof in proofs.items():
                    assert proof["release_reference"] == reference and proof["prefix"] == str(prefixes[1])
                    assert proof["source_root"] == str(source)
                    assert proof["dependency_count"] == len(material["observations"][1]["dependencies"])
                    identity = proof["runtime_identity"]
                    if name in restored_names:
                        assert identity == {"postgres_user": observed["restored_postgres"]["name"],
                            "mysql_user": observed["restored_mysql"]["name"].removesuffix("@%"),
                            "redis_user": observed["redis_user"], "redis_observer_user": observed["redis_observer_user"],
                            "postgres_preinitialized_components": COMPONENTS,
                            "mysql_preinitialized_components": ["model_configs", "application_configs", "channel_configs",
                                "sponsor_configs", "email_configs"], "checkpoint_auto_setup": False}
                    elif name == "formal-manifest-restore" and source_identity == "restricted":
                        assert identity["postgres_user"] == observed["source_maintenance_postgres_user"]
                        assert identity["mysql_user"] == observed["source_maintenance_mysql_user"]
                    else:
                        assert identity["postgres_user"] == observed["source_postgres_user"]
                        assert identity["mysql_user"] == observed["source_mysql_user"]
                        if source_identity == "restricted":
                            assert identity["postgres_preinitialized_components"] == COMPONENTS
                            assert len(identity["mysql_preinitialized_components"]) == 5
                            assert identity["checkpoint_auto_setup"] is False
                            assert identity["redis_user"] == observed["source_redis_user"]
                            assert identity["redis_observer_user"] == observed["source_redis_observer_user"]
                (tmp_path / "restricted-restored-formal-result.json").write_text(json.dumps({
                    "boundary": boundary,
                    "reference": reference, "installation_evidence": str(installation), "processes": proofs,
                    "database_identities": observed, "restored_consumer_count": len(restored_names),
                    "source_identity": source_identity,
                    "source_uses_maintenance_fixture": source_identity == "maintenance",
                    **({"pg_and_model_objects_restored_mysql_redis_retained": True}
                        if boundary == "completed_database_restore" else
                        {"pg_redis_restored_mysql_objects_retained": True} if boundary == "redis_database_restore"
                        else {"one_manifest_pg_mysql_redis_objects_and_local_file_restored": True}
                        if boundary == "mysql_redis_database_restore"
                        else {"pg_restored_mysql_redis_objects_retained": True}),
                    **({"original_terminal_result_and_objects_restored_without_execution": True}
                        if boundary == "completed_database_restore" else {"original_pending_approval_completed": True}),
                    "original_140_assertions_preserved": True,
                    "runtime_scan_and_observer_write_denied": True, "credentials_persisted": False,
                    "real_supplier_or_cross_host_proven": False}, indent=2), encoding="utf-8")

        @asynccontextmanager
        async def restored_runtime(maintenance, processes):
            # Same lazy-component preparation and permission lifecycle as the
            # original all-stores manifest consumer, after the full PG restore.
            assert await PerfMetricsStore(maintenance).initialize()
            before = database_facts(maintenance, maintenance.deep_agents.checkpoint_schema)
            mysql_before = mysql_database_facts(maintenance)
            initial_target_tables = database_rows(maintenance)
            prefix = maintenance.orchestration.redis_task_stream.rsplit(":", 1)[0]
            # Formal's default v2 stream is a distinct owned namespace. Bind
            # the actual frozen queue too, rather than deriving all scopes
            # from the TestRun queue or widening the allowed commands.
            queue_patterns = (prefix + ":*", maintenance.orchestration.agent_task_v2_stream,
                maintenance.orchestration.agent_task_v2_stream + ":dead_letter")
            patterns = (*queue_patterns, "qa:lease:*", "qa:fencing:*", "qa:quota:limits", "qa:quota:usage",
                "qa:cleanup:inventory_deliveries", maintenance.orchestration.cleanup_task_stream,
                "qa:session:*", "qa:turn:*")
            runtime_dir, observer_dir = tmp_path / "restored-redis-runtime", tmp_path / "restored-redis-observer"
            runtime_dir.mkdir()
            observer_dir.mkdir()
            async with preinitialized_runtime_identity(maintenance, processes) as runtime:
                async with scoped_redis_runtime(runtime_dir, key_patterns=patterns) as identity, scoped_redis_runtime(
                    observer_dir, key_patterns=queue_patterns, application_commands=METRICS_COMMANDS) as observer:
                    runtime.database.redis_url = identity.url
                    runtime.database.redis_metrics_url = observer.url
                    secrets.extend((runtime.database.postgres_password, runtime.database.mysql_password,
                        identity.password, observer.password))
                    pg, mysql = read_database_identities(runtime)
                    assert pg == {"name": runtime.database.postgres_user,
                        "database": maintenance.database.postgres_database}
                    assert mysql == {"name": runtime.database.mysql_user + "@%",
                        "database": maintenance.database.mysql_database}
                    assert await identity.client.acl_whoami() == identity.username
                    assert await observer.client.acl_whoami() == observer.username
                    with pytest.raises(NoPermissionError):
                        await identity.client.scan()
                    with pytest.raises(NoPermissionError):
                        await observer.client.set(prefix + ":observer-write-denied", "denied")
                    observed.update(restored_postgres=pg, restored_mysql=mysql,
                        redis_user=identity.username, redis_observer_user=observer.username)
                    try:
                        yield runtime
                    finally:
                        await processes.close()
                        after = database_facts(maintenance, maintenance.deep_agents.checkpoint_schema)
                        mysql_after = mysql_database_facts(maintenance)
                        with postgres_connect(runtime) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT status FROM {runtime.database.postgres_test_run_table}")
                            final_runs = [dict(row) for row in cur.fetchall()]
                            cur.execute(f"SELECT status,result_id::text AS result_id FROM {runtime.database.postgres_test_run_item_table}")
                            final_items = [dict(row) for row in cur.fetchall()]
                        (tmp_path / "restricted-restored-formal-databases.json").write_text(json.dumps({
                            "postgres_before": before, "postgres_after": after,
                            "mysql_before": mysql_before, "mysql_after": mysql_after,
                            "initial_target_tables": initial_target_tables,
                            "final_target_tables": database_rows(maintenance),
                            "final_runs": final_runs, "final_items": final_items}, indent=2), encoding="utf-8")

        async def execute_formal(maintenance=None, worker_stream=None):
            await formal.test_formal_case_runs_through_production_api_and_agent_v2_cli(
                tmp_path, (store, FrameworkReleaseReference.model_validate(reference)), boundary, request,
                runtime_factory=runtime_factory, object_bucket=bucket, restored_runtime_factory=restored_runtime,
                maintenance_settings=maintenance, worker_stream=worker_stream,
                stream_observer_url=os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"])

        if source_identity == "restricted":
            @asynccontextmanager
            async def prepared_source(directory):
                def processes_factory(path, settings):
                    return Processes(path, settings, python=pythons[1], source_root=source / "Agent_Server")
                async with restricted_redis_runtime(directory, processes_factory=processes_factory) as resources:
                    settings = resources[0]
                    settings.storage = service._settings.storage.model_copy(update={
                        "artifact_root_dir": settings.storage.artifact_root_dir})
                    yield resources

            async def exercise(maintenance, runtime, original_processes, queue, objects, owned):
                nonlocal source_context
                before = database_facts(maintenance, runtime.deep_agents.checkpoint_schema)
                mysql_before = mysql_database_facts(maintenance)
                selected = maintenance.model_copy(deep=True)
                selected.database.redis_url = os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"]
                selected.database.redis_metrics_url = selected.database.redis_url
                observed.update(source_maintenance_postgres_user=selected.database.postgres_user,
                    source_maintenance_mysql_user=selected.database.mysql_user,
                    source_model_table=maintenance.database.llm_model_table,
                    source_redis_user=urlsplit(runtime.database.redis_url).username,
                    source_redis_observer_user=urlsplit(runtime.database.redis_metrics_url).username)
                pg, mysql = read_database_identities(runtime)
                assert pg["name"] == runtime.database.postgres_user != selected.database.postgres_user
                assert mysql["name"] == runtime.database.mysql_user + "@%"
                assert runtime.database.mysql_user != selected.database.mysql_user
                assert observed["source_redis_user"] != observed["source_redis_observer_user"]
                secrets.extend((runtime.database.postgres_password, runtime.database.mysql_password))
                processes = ReleaseProcesses(tmp_path, runtime, python=pythons[1], source=source,
                    store=store, reference=reference)

                @asynccontextmanager
                async def selected_source(directory, *, redis_url, processes_factory):
                    assert directory == tmp_path and redis_url == os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"]
                    try:
                        yield runtime, processes, queue, objects, owned
                    finally:
                        await processes.close()

                source_context = selected_source
                try:
                    await execute_formal(selected, maintenance.orchestration.agent_task_stream + ":formal:v2")
                finally:
                    after = database_facts(maintenance, runtime.deep_agents.checkpoint_schema)
                    mysql_after = mysql_database_facts(maintenance)
                    (tmp_path / "restricted-formal-source-databases.json").write_text(json.dumps({
                        "postgres_before": before, "postgres_after": after,
                        "mysql_before": mysql_before, "mysql_after": mysql_after}, indent=2), encoding="utf-8")
                structure = lambda facts: {name: {key: value for key, value in item.items() if key != "rows_sha256"}
                    for name, item in facts.items()}
                assert structure(before) == structure(after)
                migrations = runtime.deep_agents.checkpoint_schema + ".checkpoint_migrations"
                assert before[migrations] == after[migrations]
                assert_mysql_runtime_originals(mysql_before, mysql_after, maintenance.database.llm_model_table)

            await run_prepared_entries(tmp_path, (store, source, FrameworkReleaseReference.model_validate(reference)),
                runtime_factory=prepared_source, runtime_exercise=exercise)
        else:
            await execute_formal()
    for directory in (tmp_path / "restored-redis-runtime", tmp_path / "restored-redis-observer"):
        cleanup = json.loads((directory / "redis-runtime-cleanup.json").read_bytes())
        assert cleanup["owned_acl_user_removed"] and cleanup["fresh_authentication_revoked"]
        assert cleanup["original_admin_acl_unchanged"]
    for path in tmp_path.rglob("*"):
        if path.is_file():
            assert not any(value.encode() in path.read_bytes() for value in secrets), path.name
