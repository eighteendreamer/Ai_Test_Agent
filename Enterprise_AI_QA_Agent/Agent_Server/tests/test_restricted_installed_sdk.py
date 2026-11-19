"""One nonempty installed workload runs under combined DB and S3 identities."""
from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import json
import os

from botocore.exceptions import ClientError
import pytest

from src.runtime.framework_release_archive import FrameworkReleaseReference
from src.application.test_cases.planning_service import PLANNING_CONFIG_KEY
from src.schemas.case_planning import CasePlanningPolicy
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_sdk_main,
)
from tests.test_execution_worker_cli import Processes,isolated_runtime
from tests.test_framework_installed_approval import ReleaseProcesses,build_installed_release_pair
from tests.test_preinitialized_full_runtime import (
    COMPONENTS,MYSQL_FIELDS,assert_mysql_runtime_originals,database_facts,mysql_database_facts,
    test_exact_preinitialized_release_runs_main_and_both_v2_worker_entries as run_restricted_entries,
)
from tests.test_rustfs_installed_sdk import scoped_installed_releases
from tests.test_rustfs_scoped_runtime import error_code,scoped_storage


pytestmark=pytest.mark.skipif(any(os.getenv(name)!="1" for name in (
    "RUN_OFFLINE_RELEASE_INSTALL","RUN_LIVE_EXECUTION_CLI_TESTS","RUN_LIVE_RUSTFS_TESTS")),
    reason="requires original fixed offline wheels, two independent releases and authorized local stores")


@pytest.mark.asyncio
async def test_independent_original_sdk_workload_combines_restricted_pg_mysql_and_scoped_objects(
        tmp_path,scoped_installed_releases,*,runtime_context=isolated_runtime,metrics_probe=None):
    evidence,material,pythons,prefixes=scoped_installed_releases
    store,references,sources=await build_installed_release_pair(tmp_path,scoped_installed_releases)
    reference,source=references[1],sources[1]
    uuid_pattern="????????-????-????-????-????????????"
    async with scoped_storage(tmp_path,object_patterns=(
        "framework-models/*",f"{uuid_pattern}/{uuid_pattern}/performance-test-runner/*")) as (service,admin,bucket):
        storage=service._settings.storage
        verified={}
        protected_credentials=[storage.rustfs_access_key,storage.rustfs_secret_key,storage.rustfs_session_token]

        @asynccontextmanager
        async def runtime_factory(directory):
            def processes_factory(path,settings):
                return Processes(path,settings,python=pythons[1],source_root=source/"Agent_Server")
            async with runtime_context(directory,processes_factory=processes_factory) as ports:
                settings=ports[0]
                settings.storage=storage.model_copy(update={"artifact_root_dir":settings.storage.artifact_root_dir})
                yield ports

        async def exercise(maintenance,runtime,original_processes,queue,objects,owned):
            assert runtime.database.postgres_preinitialized_components==COMPONENTS
            assert len(runtime.database.mysql_preinitialized_components)==len(MYSQL_FIELDS)==5
            assert not runtime.deep_agents.checkpoint_auto_setup
            assert runtime.database.postgres_user!=maintenance.database.postgres_user
            assert runtime.database.mysql_user!=maintenance.database.mysql_user
            protected_credentials.extend([runtime.database.postgres_password,runtime.database.mysql_password])
            schema=runtime.deep_agents.checkpoint_schema
            before=database_facts(maintenance,schema)
            mysql_before=mysql_database_facts(maintenance)
            processes=ReleaseProcesses(tmp_path,runtime,python=pythons[1],source=source,
                store=store,reference=reference)

            @asynccontextmanager
            async def business_runtime(directory):
                assert directory==tmp_path
                try:
                    yield runtime,processes,queue,objects,owned
                finally:
                    await processes.close()

            await run_sdk_main(tmp_path,(store,source,FrameworkReleaseReference.model_validate(reference)),
                "approved","openai_chat_completions",runtime_factory=business_runtime,
                submission_deadline_seconds=900,metrics_probe=metrics_probe)
            assert all(child.poll() is not None for child,*_ in processes.children)
            outcome=json.loads((tmp_path/"sdk-main-result.json").read_bytes())
            expected_policy=CasePlanningPolicy(action_binding_protocol="case-action-binding-v1").model_dump(mode="json")
            project_id=outcome["run"]["run"]["project_id"]
            expected_insert={"scope_key":project_id,"config_key":PLANNING_CONFIG_KEY,
                "revision":1,"payload":expected_policy}
            after=database_facts(maintenance,schema)
            mysql_after=mysql_database_facts(maintenance)
            structure=lambda values:{name:{key:value for key,value in item.items() if key!="rows_sha256"}
                for name,item in values.items()}
            (tmp_path/"combined-runtime-observations.json").write_text(json.dumps({
                "postgres_before":before,"postgres_after":after,
                "mysql_before":mysql_before,"mysql_after":mysql_after,
                "expected_project_policy":expected_insert},indent=2),encoding="utf-8")
            assert structure(after)==structure(before)
            assert after[schema+".checkpoint_migrations"]==before[schema+".checkpoint_migrations"]
            assert outcome["run"]["run"]["plan_snapshot"]["plan"]["config_snapshot"]=={
                "scope_key":project_id,"revision":1,"policy":expected_policy}
            assert_mysql_runtime_originals(mysql_before,mysql_after,runtime.database.llm_model_table,
                application_table=runtime.database.application_config_table,application_insert=expected_insert)
            assert outcome["provider_requests"]==6 and len(outcome["native_messages"])==4
            assert outcome["run"]["items"][0]["status"]=="passed" and outcome["job"]["status"]=="completed"
            assert len(outcome["ledger"])==5 and all(call["phase"]=="completed" for call in outcome["ledger"])
            for call in outcome["ledger"]:
                refs=[call["request"],*[entry["response"] for entry in call["response_observations"]],
                    *[value for wire in call["wire_observations"] for value in (wire["request"],wire["response"])]]
                for value in refs:
                    assert value is not None and value["storage_uri"].startswith("rustfs://"+bucket+"/framework-models/")
                    raw=(await service.read_object_uri(value["storage_uri"]))["content"]
                    assert len(raw)==value["size_bytes"] and hashlib.sha256(raw).hexdigest()==value["sha256"]
                    verified[value["storage_uri"]]={"size_bytes":len(raw),"sha256":value["sha256"]}
            for value in outcome["job"]["output_payload"].get("artifacts",[]):
                uri=str(value.get("path") or "")
                if uri.startswith("rustfs://"):
                    assert uri.startswith("rustfs://"+bucket+"/"+outcome["binding"]["session_id"]+"/")
                    raw=(await service.read_object_uri(uri))["content"]
                    assert len(raw)==value["size_bytes"] and hashlib.sha256(raw).hexdigest()==value["sha256"]
                    verified[uri]={"size_bytes":len(raw),"sha256":value["sha256"]}
            assert verified
            (tmp_path/"combined-runtime-originals.json").write_text(json.dumps({
                "postgres_structure_before":structure(before),"postgres_structure_after":structure(after),
                "mysql_before":mysql_before,"mysql_after":mysql_after,
                "checkpoint_migrations_unchanged":True,"existing_non_model_mysql_rows_preserved":True,
                "expected_project_policy":expected_insert,"application_policy_delta_checked":True},
                indent=2),encoding="utf-8")

        await run_restricted_entries(tmp_path,(store,source,FrameworkReleaseReference.model_validate(reference)),
            runtime_factory=runtime_factory,runtime_exercise=exercise)
        proofs={path.name:json.loads(path.read_bytes()) for path in tmp_path.glob("*.release.json")}
        assert set(proofs)=={name+".release.json" for name in (
            "sdk-main-api","sdk-run-admission","sdk-v2-0","sdk-v2-1",
            "sdk-run-terminal-ack","sdk-v2-terminal-duplicate")}
        for proof in proofs.values():
            assert proof["release_reference"]==reference and proof["prefix"]==str(prefixes[1])
            assert proof["source_root"]==str(source) and proof["dependency_count"]==len(material["observations"][1]["dependencies"])
            assert proof["src_module_count"]>100 and proof["anthropic_config_empty"]
            assert proof["phase"]==("imports_checked" if proof["module"]=="uvicorn" else "returned")
        with pytest.raises(ClientError) as denied:
            service._rustfs_client().put_object(Bucket=bucket,Key="foreign/disallowed.json",Body=b"denied")
        assert error_code(denied.value)[1]==403
        (tmp_path/"combined-restricted-sdk-result.json").write_text(json.dumps({
            "installation_evidence":str(evidence),"reference":reference,"processes":proofs,
            "postgres_preinitialized_components":COMPONENTS,"mysql_preinitialized_components":5,
            "pg_without_ddl_checkpoint_delete_or_truncate":True,"mysql_global_usage_table_specific_rights":True,
            "scoped_s3_paths":True,"verified_original_objects":verified,"foreign_put_denied":True,
            "application_policy_delta_checked":True,
            "controlled_loopback_provider":True,"redis_identity":"not asserted here; inspect explicit runtime context evidence",
            "cross_host_or_all_mode_acceptance_proven":False,"credentials_persisted":False},indent=2),encoding="utf-8")
        for path in tmp_path.rglob("*"):
            if path.is_file():
                raw=path.read_bytes()
                assert not any(value.encode() in raw for value in protected_credentials),(
                    "Owned runtime credentials appeared in persisted evidence",path.name)
