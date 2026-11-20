"""Reuse the original read-only review through independently installed clients."""
from contextlib import asynccontextmanager
import hashlib
import json
import os

import pytest

from src.schemas.framework_release import FrameworkReleaseReference
from tests import test_code_review_execution_cli as review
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
@pytest.mark.parametrize("boundary", ["complete", "asset_gap", "after_asset", "after_snapshot",
    "final_transaction", "projected", "snapshot_second_loss"])
async def test_independent_review_preserves_fixed_source_and_native_recovery_under_restricted_stores(
        tmp_path, scoped_installed_releases, monkeypatch, boundary):
    installation, material, pythons, prefixes = scoped_installed_releases
    store, references, sources = await build_installed_release_pair(tmp_path, scoped_installed_releases)
    reference, source = references[1], sources[1]
    async with scoped_storage(tmp_path, object_patterns=("framework-models/*",)) as (service, admin, bucket):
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
            async def business_runtime(directory):
                assert directory == tmp_path
                try:
                    yield runtime, processes, queue, objects, owned
                finally:
                    await processes.close()

            await review.test_code_review_reads_fixed_project_and_preserves_evidence_through_production_cli(
                tmp_path, (store, FrameworkReleaseReference.model_validate(reference)), monkeypatch, boundary,
                runtime_factory=business_runtime, maintenance_settings=maintenance, object_bucket=bucket,
                worker_stream=maintenance.orchestration.agent_task_stream + ":review:v2",
                stream_observer_url=os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"])
            evidence = json.loads((tmp_path / "code-review-cli-evidence.json").read_bytes())
            assert evidence["boundary"] == boundary
            assert len(evidence["model_ledger"]) == 2
            assert evidence["terminal_replay_additional_calls"] == 0
            assert evidence["structured_guidance"] == review.GUIDANCE
            if boundary != "complete":
                assert evidence["native_oracle"] is not None
                assert evidence["projected_stage"]["phase"] == "projected"
                assert len(evidence["native_oracle"]["messages"]) == 6
                links = evidence["projected_stage"]["recoveries"]
                assert len(links) == (2 if boundary == "snapshot_second_loss" else 1)
                assert links[-1]["resume_phase"] == ("settling" if boundary == "projected" else "finalizing")
                for markers in evidence["recovery_markers"].values():
                    assert markers["official_chat_model_created"] == markers["deep_agent_root_stream_bound"] == 0
            if boundary in {"after_snapshot", "final_transaction", "snapshot_second_loss"}:
                assert evidence["partial_rows"] is not None
                assert evidence["projected_stage"]["source_manifest"]["snapshot_projection_commit"]
            if boundary == "snapshot_second_loss":
                assert evidence["late_owner_write_rejected"] and evidence["lost_task_id"]
                assert evidence["terminal_lost_sha256"] and evidence["terminal_origin_sha256"]
            after = database_facts(maintenance, runtime.deep_agents.checkpoint_schema)
            def structure(facts):
                return {name: {key: value for key, value in item.items() if key != "rows_sha256"}
                    for name, item in facts.items()}
            assert structure(after) == structure(before)
            assert_mysql_runtime_originals(mysql_before, mysql_database_facts(maintenance),
                maintenance.database.llm_model_table)
            assert runtime.database.postgres_preinitialized_components == COMPONENTS
            verified = {}
            for item in evidence["verified_model_objects"]:
                content = (await service.read_object_uri(item["storage_uri"]))["content"]
                assert len(content) == item["size_bytes"]
                assert hashlib.sha256(content).hexdigest() == item["sha256"]
                verified[item["storage_uri"]] = {"size_bytes": len(content), "sha256": item["sha256"]}
            assert verified
            proofs = {path.name: json.loads(path.read_bytes()) for path in tmp_path.glob("*.release.json")}
            expected = {"code-review-api", "code-review-terminal-replay"} | ({"code-review-worker"}
                if boundary == "complete" else {"code-review-killed", "code-review-recovery-admission",
                    "code-review-recovery-finalizer"})
            if boundary == "snapshot_second_loss":
                expected |= {"code-review-recovery-lost", "code-review-recovery-admission-second"}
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
            (tmp_path / "restricted-code-review-result.json").write_text(json.dumps({
                "boundary": boundary, "reference": reference, "processes": proofs,
                "installation_evidence": str(installation), "verified_model_objects": verified,
                "original_review_and_recovery_assertions_preserved": True,
                "runtime_database_structure_and_mysql_originals_unchanged": True,
                "controlled_loopback_model": True, "real_supplier_quality_proven": False,
                "credentials_persisted": False}, indent=2), encoding="utf-8")

        await run_prepared_entries(tmp_path, (store, source, FrameworkReleaseReference.model_validate(reference)),
            runtime_factory=runtime_factory, runtime_exercise=exercise)
    for directory in (tmp_path, tmp_path / "redis-observer"):
        cleanup = json.loads((directory / "redis-runtime-cleanup.json").read_bytes())
        assert cleanup["owned_acl_user_removed"] and cleanup["fresh_authentication_revoked"]
