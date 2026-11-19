"""Restore nonempty independent source/data under original scoped S3 rights."""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
import hashlib
import json
import os

from botocore.exceptions import ClientError
import pytest

from tests.test_framework_installed_manifest import (
    test_independent_manifest_restore_continues_original_pending_approval as run_manifest,
)
from tests.test_framework_mysql_backup import mysql_tools
from tests.test_framework_postgres_backup import postgres_commands
from tests.test_execution_worker_cli import isolated_runtime
from tests.test_rustfs_installed_sdk import scoped_installed_releases
from tests.test_rustfs_scoped_runtime import error_code, scoped_storage


pytestmark=pytest.mark.skipif(any(os.getenv(name)!="1" for name in (
    "RUN_OFFLINE_RELEASE_INSTALL","RUN_LIVE_EXECUTION_CLI_TESTS",
    "RUN_LIVE_RUSTFS_TESTS","RUN_LIVE_MYSQL_BACKUP_TESTS")),
    reason="requires fixed offline wheels and authorized PG/MySQL/RustFS/Redis plus existing native backup clients")


@pytest.mark.asyncio
@pytest.mark.parametrize("decision",["approved","denied"])
async def test_independent_retained_manifest_restores_pending_approval_with_scoped_objects(
    tmp_path,scoped_installed_releases,postgres_commands,mysql_tools,decision,*,
    restored_runtime_factory=None,extra_process_names=()):
    uuid_pattern="????????-????-????-????-????????????"
    patterns=("framework-models/*",f"{uuid_pattern}/{uuid_pattern}/performance-test-runner/*")
    async with scoped_storage(tmp_path,runtime_uploads=True,object_patterns=patterns) as (service,admin,bucket):
        storage=service._settings.storage
        credentials=(storage.rustfs_access_key,storage.rustfs_secret_key,storage.rustfs_session_token)
        verified={}

        @asynccontextmanager
        async def runtime(directory,**options):
            async with isolated_runtime(directory,**options) as resources:
                settings,_,_,_,_=resources
                settings.storage=storage.model_copy(update={
                    "artifact_root_dir":settings.storage.artifact_root_dir})
                yield resources
                # The original Runtime fixture removes its owned objects on
                # exit. Read their bytes at the shared resource boundary first.
                outcome=json.loads((tmp_path/"sdk-main-result.json").read_bytes())
                budgets=json.loads((tmp_path/"sdk-main-model-finally.json").read_bytes())
                rows,=[value for name,value in budgets.items() if name.endswith("_model_budget")]
                policy,=[row["policy"] for row in rows]
                created=datetime.fromisoformat(outcome["binding"]["created_at"].replace("Z","+00:00"))
                deadline=datetime.fromisoformat(policy["deadline_at"].replace("Z","+00:00"))
                assert (deadline-created).total_seconds()==900
                for call in outcome["ledger"]:
                    references=[call["request"],
                        *[entry["response"] for entry in call["response_observations"]],
                        *[value for wire in call["wire_observations"] for value in (wire["request"],wire["response"])]]
                    for value in references:
                        assert value is not None and value["storage_uri"].startswith("rustfs://"+bucket+"/framework-models/")
                        raw=(await service.read_object_uri(value["storage_uri"]))["content"]
                        assert len(raw)==value["size_bytes"] and hashlib.sha256(raw).hexdigest()==value["sha256"]
                        verified[value["storage_uri"]]={"sha256":value["sha256"],"size_bytes":len(raw)}
                assert verified

        await run_manifest(tmp_path,scoped_installed_releases,postgres_commands,mysql_tools,
            decision,"retention",runtime_factory=runtime,submission_deadline_seconds=900,
            restored_runtime_factory=restored_runtime_factory,extra_process_names=extra_process_names)
        installed=json.loads((tmp_path/"installed-manifest-result.json").read_bytes())
        restored=json.loads((tmp_path/"manifest-restore-evidence.json").read_bytes())
        strict=json.loads((tmp_path/"strict-gate-result.json").read_bytes())
        outcome=json.loads((tmp_path/"sdk-main-result.json").read_bytes())
        assert installed["decision"]==decision and installed["recovery_gate"]=="retention"
        assert strict["retention"]["status"]=="complete" and strict["strict_deployment_accepted"]
        assert restored["object_restore"]["created"]>0 and restored["object_restore"]["existing"]==0
        assert restored["original_tables"]==restored["restored_tables"]
        assert restored["mysql_restore"]["original_tables"]==restored["mysql_restore"]["restored_tables"]
        assert restored["source_unchanged_after_target_consumption"]
        assert restored["mysql_restore"]["source_unchanged_after_target_consumption"]
        assert len(installed["processes"])==15+len(extra_process_names)
        assert outcome["provider_requests"]==(6 if decision=="approved" else 3)
        assert outcome["run"]["items"][0]["status"]==("passed" if decision=="approved" else "blocked")
        for uri in verified:
            with pytest.raises(ClientError) as removed:
                admin.head_object(Bucket=bucket,Key=uri.removeprefix("rustfs://"+bucket+"/"))
            assert error_code(removed.value)[1]==404
        with pytest.raises(ClientError) as denied:
            service._rustfs_client().put_object(Bucket=bucket,Key="foreign/disallowed.json",Body=b"denied")
        assert error_code(denied.value)[1]==403
        (tmp_path/"scoped-installed-manifest-result.json").write_text(json.dumps({
            "decision":decision,"manifest_id":installed["manifest_id"],"reference":installed["reference"],
            "restored_object_count":restored["object_restore"]["created"],
            "verified_ledger_objects":verified,"independent_processes":15,
            "initial_deadline_seconds":900,"original_owned_objects_cleaned_after_verification":True,
            "foreign_write_denied":True,"original_source_preserved":True,
            "pg_mysql_credentials":"fixture maintenance; scoped object identity",
            "controlled_loopback_provider":True,"credentials_persisted":False},indent=2),encoding="utf-8")
        for path in tmp_path.rglob("*"):
            if path.is_file() and path.suffix not in {".zip",".dump",".png"}:
                content=path.read_bytes()
                assert not any(value.encode() in content for value in credentials),(
                    "Temporary object credentials appeared in persisted evidence",path.name)
