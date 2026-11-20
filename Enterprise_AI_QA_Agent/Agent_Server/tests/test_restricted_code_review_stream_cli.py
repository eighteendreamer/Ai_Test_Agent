"""Keep the original SSE/cancel/follow-up protocol under restricted stores."""
from contextlib import asynccontextmanager
import hashlib
import json
import os

import pytest

from src.schemas.framework_release import FrameworkReleaseReference
from tests import test_code_review_stream_cli as streaming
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
@pytest.mark.parametrize("control", ["complete", "interrupt", "queued_followup", "interrupting_followup"])
async def test_independent_stream_control_preserves_original_protocol_under_restricted_stores(
        tmp_path, scoped_installed_releases, monkeypatch, control):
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
            runtime.deep_agents.new_turns_enabled = True
            processes = ReleaseProcesses(tmp_path, runtime, python=pythons[1], source=source,
                store=store, reference=reference)

            @asynccontextmanager
            async def business_runtime(directory):
                assert directory == tmp_path
                try:
                    yield runtime, processes, queue, objects, owned
                finally:
                    await processes.close()

            await streaming.test_code_review_provider_prefix_is_persisted_and_replayed_before_completion(
                tmp_path, (store, FrameworkReleaseReference.model_validate(reference)), monkeypatch, control,
                runtime_factory=business_runtime, object_bucket=bucket,
                worker_stream=maintenance.orchestration.agent_task_stream + ":stream:v2",
                stream_observer_url=os.environ["QA_ISOLATED_RUNTIME_REDIS_URL"])
            interrupted = control in {"interrupt", "interrupting_followup"}
            followup = control in {"queued_followup", "interrupting_followup"}
            name = "review-interrupt-evidence.json" if interrupted else "review-stream-evidence.json"
            evidence = json.loads((tmp_path / name).read_bytes())
            assert evidence["control"] == control and evidence["model_calls"] == 2
            assert evidence["first_delta"]["payload"]["delta"] == streaming.FIRST
            if interrupted:
                assert evidence["provider_connection_closed"] and not evidence["provider_suffix_released"]
                assert evidence["model_phases"] == ["completed", "invoking"]
                assert evidence["terminal_replay_additional_calls"] == 0
            else:
                assert sorted(evidence["model_phases_at_first_delta"]) == ["completed", "invoking"]
            proofs = {path.name: json.loads(path.read_bytes()) for path in tmp_path.glob("*.release.json")}
            expected = {"review-stream-api", "review-stream-worker"}
            if interrupted:
                expected.add("review-interrupt-replay")
            verified_objects = list(evidence["verified_objects"])
            future = None
            if followup:
                future = json.loads((tmp_path / "review-followup-evidence.json").read_bytes())
                assert future["current_input_count"] == 1 and future["model_calls"] == 4
                assert future["original_binding"] != future["future_binding"]
                assert future["original_phases"] == (["completed", "invoking"] if interrupted
                    else ["completed", "completed"])
                assert len(future["future_ledger"]) == 2
                assert all(row["phase"] == "completed" for row in future["future_ledger"])
                verified_objects.extend(future["verified_objects"])
                expected |= {"review-followup-worker", "review-followup-replay-0", "review-followup-replay-1"}
            assert set(proofs) == {name + ".release.json" for name in expected}
            after = database_facts(maintenance, runtime.deep_agents.checkpoint_schema)
            def structure(facts):
                return {name: {key: value for key, value in item.items() if key != "rows_sha256"}
                    for name, item in facts.items()}
            assert structure(after) == structure(before)
            assert_mysql_runtime_originals(mysql_before, mysql_database_facts(maintenance),
                maintenance.database.llm_model_table)
            verified = {}
            for item in verified_objects:
                content = (await service.read_object_uri(item["storage_uri"]))["content"]
                assert len(content) == item["size_bytes"] and hashlib.sha256(content).hexdigest() == item["sha256"]
                verified[item["storage_uri"]] = {"size_bytes": len(content), "sha256": item["sha256"]}
                owned.append(item["storage_uri"])
            assert len(verified) == ((5 if interrupted else 8) + (8 if followup else 0))
            for proof in proofs.values():
                assert proof["release_reference"] == reference and proof["prefix"] == str(prefixes[1])
                assert proof["source_root"] == str(source)
                assert proof["dependency_count"] == len(material["observations"][1]["dependencies"])
                identity = proof["runtime_identity"]
                assert identity["postgres_user"] == runtime.database.postgres_user
                assert identity["mysql_user"] == runtime.database.mysql_user
                assert identity["redis_user"] and identity["redis_observer_user"] != identity["redis_user"]
                assert identity["postgres_preinitialized_components"] == COMPONENTS
                assert len(identity["mysql_preinitialized_components"]) == 5
                assert identity["checkpoint_auto_setup"] is False
            (tmp_path / "restricted-review-stream-result.json").write_text(json.dumps({
                "control": control, "reference": reference, "installation_evidence": str(installation),
                "processes": proofs, "verified_model_objects": verified,
                "original_stream_cancel_followup_assertions_preserved": True,
                "interrupted_unresolved_call_preserved": interrupted,
                "future_current_input_once": followup,
                "runtime_database_structure_and_mysql_originals_unchanged": True,
                "controlled_loopback_provider": True, "real_supplier_or_latency_baseline_proven": False,
                "credentials_persisted": False}, indent=2), encoding="utf-8")

        await run_prepared_entries(tmp_path, (store, source, FrameworkReleaseReference.model_validate(reference)),
            runtime_factory=runtime_factory, runtime_exercise=exercise)
    for directory in (tmp_path, tmp_path / "redis-observer"):
        cleanup = json.loads((directory / "redis-runtime-cleanup.json").read_bytes())
        assert cleanup["owned_acl_user_removed"] and cleanup["fresh_authentication_revoked"]
