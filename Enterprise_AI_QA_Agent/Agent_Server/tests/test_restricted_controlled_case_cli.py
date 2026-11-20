"""Original formal API case through independently installed restricted clients."""
from contextlib import asynccontextmanager
import hashlib
import json
import os

import pytest

from src.schemas.framework_release import FrameworkReleaseReference
from tests import test_controlled_case_execution_cli as formal
from tests.test_all_stores_restricted_sdk import restricted_redis_runtime
from tests.test_execution_worker_cli import Processes
from tests.test_framework_installed_approval import ReleaseProcesses, build_installed_release_pair
from tests.test_preinitialized_full_runtime import (
    COMPONENTS, assert_mysql_runtime_originals, database_facts, mysql_database_facts,
    test_exact_preinitialized_release_runs_main_and_both_v2_worker_entries as run_prepared_entries,
)
from tests.test_rustfs_installed_sdk import scoped_installed_releases
from tests.test_rustfs_scoped_runtime import scoped_storage


pytestmark = pytest.mark.skipif(any(os.getenv(name) != "1" for name in (
    "RUN_OFFLINE_RELEASE_INSTALL", "RUN_LIVE_EXECUTION_CLI_TESTS", "RUN_LIVE_RUSTFS_TESTS")),
    reason="requires original fixed installs and authorized existing four-store services")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["complete", "settlement_rollback", "stop_before_admission"])
async def test_independent_formal_case_preserves_reviewed_versions_approvals_and_results_under_restricted_stores(
    tmp_path, scoped_installed_releases, boundary,
):
    installation, material, pythons, prefixes = scoped_installed_releases
    store, references, sources = await build_installed_release_pair(tmp_path, scoped_installed_releases)
    reference, source = references[1], sources[1]
    async with scoped_storage(tmp_path, runtime_uploads=True,
        object_patterns=("framework-models/*",)) as (service, admin, bucket):

        @asynccontextmanager
        async def runtime_factory(directory):
            def processes_factory(path, settings):
                return Processes(path, settings, python=pythons[1], source_root=source / "Agent_Server")
            async with restricted_redis_runtime(directory, processes_factory=processes_factory) as resources:
                settings = resources[0]
                settings.storage = service._settings.storage.model_copy(update={
                    "artifact_root_dir": settings.storage.artifact_root_dir})
                yield resources

        async def exercise(maintenance, runtime, original_processes, queue, objects, owned):
            before = database_facts(maintenance, runtime.deep_agents.checkpoint_schema)
            mysql_before = mysql_database_facts(maintenance)
            processes = ReleaseProcesses(tmp_path, runtime, python=pythons[1], source=source,
                store=store, reference=reference)

            @asynccontextmanager
            async def business_runtime(directory, *, redis_url):
                assert directory == tmp_path and redis_url == os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"]
                try:
                    yield runtime, processes, queue, objects, owned
                finally:
                    await processes.close()

            try:
                await formal.test_formal_case_runs_through_production_api_and_agent_v2_cli(
                    tmp_path, (store, FrameworkReleaseReference.model_validate(reference)), boundary, None,
                    runtime_factory=business_runtime, object_bucket=bucket, maintenance_settings=maintenance,
                    worker_stream=maintenance.orchestration.agent_task_stream + ":formal:v2",
                    stream_observer_url=os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"])
            finally:
                after = database_facts(maintenance, runtime.deep_agents.checkpoint_schema)
                mysql_after = mysql_database_facts(maintenance)
                (tmp_path / "restricted-formal-database-observations.json").write_text(json.dumps({
                    "postgres_before": before, "postgres_after": after,
                    "mysql_before": mysql_before, "mysql_after": mysql_after}, indent=2), encoding="utf-8")
            stopped = boundary == "stop_before_admission"
            evidence_path = "formal-stop-evidence.json" if stopped else "formal-cli-evidence.json"
            evidence = json.loads((tmp_path / evidence_path).read_bytes())
            assert evidence["boundary"] == boundary and len(evidence["model_calls"]) == 5
            assert len(evidence["model_ledger"]) == 4
            lost_id = evidence["lost_task_id"]
            if stopped:
                assert evidence["session"]["control_state"] == "interrupted" and not evidence["session"]["is_resumable"]
                assert evidence["run_detail"]["run"]["status"] == "running" and evidence["run_detail"]["results"] == []
                assert len(evidence["run_detail"]["items"]) == 1 and evidence["run_detail"]["items"][0]["status"] == "running"
                assert evidence["run_detail"]["items"][0]["result_id"] is None
                event = evidence["stop_event"]
                assert event["type"] == "runtime.interrupt_requested" and event["payload"]["task_id"] == lost_id
                assert event["payload"]["scope"] == "controlled_case_recovery_settlement_only"
                assert event["payload"]["owner_revoked"] is False and event["payload"]["automatic_resume"] is False
                assert set(evidence["queue_state"]) == {"agent", "run"}
                assert all(state["pending"] == 1 and state["dead_letter"] == 0
                    and state["last_delivered_id"] == state["last_generated_id"]
                    for state in evidence["queue_state"].values())
                assert evidence["session_sha256"] and evidence["terminal_tasks_sha256"]
            else:
                assert [task["operation"] for task in evidence["agent_tasks"]] == [
                    "case_execute", *(["case_approval"] * 3), *(["case_settle"] if lost_id else [])]
                assert all(task["status"] == ("recovery_required" if task["id"] == lost_id else "completed")
                    and task["attempt_no"] == 1 for task in evidence["agent_tasks"])
                assert evidence["terminal_replay_additional_model_calls"] == evidence["terminal_replay_additional_effects"] == 0
                assert len(evidence["tool_job_ids"]) == 3 and evidence["result_id"]
            if boundary in {"settlement_rollback", "stop_before_admission"}:
                assert lost_id
                before_loss = json.loads((tmp_path / "formal-before-settlement-loss.json").read_bytes())
                assert lost_id == before_loss["lost_task_id"] and evidence["lost_producer_identity_sha256"]
                assert before_loss["assessment"]["completion"]["status"] == "passed"
                assert before_loss["assessment"]["verification_results"]
                assert evidence["model_ledger"] == before_loss["model_ledger"]
                assert before_loss["native"]["checkpoints"] and before_loss["snapshots"]
                if stopped:
                    assert evidence["assessment"] == before_loss["assessment"]
                    assert evidence["native"] == before_loss["native"] and evidence["snapshots"] == before_loss["snapshots"]
            else:
                assert lost_id is None
            assert [row[0] for row in evidence["tool_effects"]] == ["POST", "GET", "DELETE"]

            def structure(facts):
                return {name: {key: value for key, value in item.items() if key != "rows_sha256"}
                    for name, item in facts.items()}
            assert structure(after) == structure(before)
            assert after[runtime.deep_agents.checkpoint_schema + ".checkpoint_migrations"] == before[
                runtime.deep_agents.checkpoint_schema + ".checkpoint_migrations"]
            assert_mysql_runtime_originals(mysql_before, mysql_after, maintenance.database.llm_model_table)
            assert runtime.database.postgres_preinitialized_components == COMPONENTS
            verified = {}
            for item in evidence["verified_model_objects"]:
                assert item["storage_uri"].startswith("rustfs://" + bucket + "/framework-models/")
                content = (await service.read_object_uri(item["storage_uri"]))["content"]
                assert len(content) == item["size_bytes"] and hashlib.sha256(content).hexdigest() == item["sha256"]
                verified[item["storage_uri"]] = {"size_bytes": len(content), "sha256": item["sha256"]}
            assert len(verified) == 16
            safe_bucket = runtime.storage.rustfs_upload_safe_bucket
            safe = admin.list_objects_v2(Bucket=safe_bucket).get("Contents", [])
            assert len(safe) == 1 and safe[0]["Key"].startswith("api-docs/") and "/safe/" in safe[0]["Key"]
            response = admin.get_object(Bucket=safe_bucket, Key=safe[0]["Key"])
            try:
                assert response["Body"].read() == (tmp_path / "formal-case-source.md").read_bytes()
            finally:
                response["Body"].close()
            for name in (runtime.storage.rustfs_upload_temp_bucket, runtime.storage.rustfs_upload_quarantine_bucket):
                assert admin.list_objects_v2(Bucket=name).get("KeyCount", 0) == 0

            proofs = {path.name: json.loads(path.read_bytes()) for path in tmp_path.glob("*.release.json")}
            expected = {"formal-case-api", "formal-case-run-worker",
                *["formal-case-v2-" + str(index) for index in range(3 if stopped else 4)]}
            if stopped:
                expected |= {"formal-final-approval-killed", "formal-admission-killed",
                    "formal-stopped-replay-0", "formal-stopped-replay-1"}
            else:
                expected |= {"formal-run-deferred-terminal", "formal-case-terminal-replay-0",
                    "formal-case-terminal-replay-1", "formal-run-terminal-replay"}
            if boundary == "settlement_rollback":
                expected |= {"formal-final-approval-killed", "formal-loss-redelivery", "formal-case-terminal-replay-2"}
            assert set(proofs) == {name + ".release.json" for name in expected}
            for proof in proofs.values():
                assert proof["release_reference"] == reference and proof["prefix"] == str(prefixes[1])
                assert proof["source_root"] == str(source)
                assert proof["dependency_count"] == len(material["observations"][1]["dependencies"])
                identity = proof["runtime_identity"]
                assert identity["postgres_user"] == runtime.database.postgres_user
                assert identity["mysql_user"] == runtime.database.mysql_user
                assert identity["redis_user"] and identity["redis_observer_user"] != identity["redis_user"]
                assert identity["postgres_preinitialized_components"] == COMPONENTS
                assert identity["checkpoint_auto_setup"] is False
            (tmp_path / "restricted-formal-case-result.json").write_text(json.dumps({
                "boundary": boundary, "reference": reference, "processes": proofs, "installation_evidence": str(installation),
                "verified_model_objects": verified, "reviewed_version_original_chain": True,
                "three_actual_http_effects_and_three_approvals": True,
                **({"stopped_replay_additional_calls_or_effects": 0} if stopped
                    else {"terminal_replay_additional_calls_or_effects": 0}),
                "controlled_loopback_model": True, "real_supplier_quality_proven": False,
                "credentials_persisted": False}, indent=2), encoding="utf-8")

        await run_prepared_entries(tmp_path, (store, source, FrameworkReleaseReference.model_validate(reference)),
            runtime_factory=runtime_factory, runtime_exercise=exercise)
    for directory in (tmp_path, tmp_path / "redis-observer"):
        cleanup = json.loads((directory / "redis-runtime-cleanup.json").read_bytes())
        assert cleanup["owned_acl_user_removed"] and cleanup["fresh_authentication_revoked"]
