"""Real production processes and business Runner under owned STS object rights."""
from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import json
import os

from botocore.exceptions import ClientError
import pytest

from tests.test_execution_worker_cli import (
    child_environment, exercise_production_execution_cli, isolated_runtime,
)
from tests.test_rustfs_scoped_runtime import error_code, scoped_storage


pytestmark=pytest.mark.skipif(
    any(os.getenv(name)!="1" for name in ("RUN_LIVE_RUSTFS_TESTS","RUN_LIVE_EXECUTION_CLI_TESTS")),
    reason="requires authorized existing RustFS, isolated PG/MySQL and explicit test Redis; local HTTP only")


@pytest.mark.asyncio
async def test_production_execution_preserves_approval_and_business_artifacts_under_scoped_sts(tmp_path,monkeypatch):
    async with scoped_storage(tmp_path,runtime_uploads=True) as (service,admin,bucket):
        storage=service._settings.storage
        bucket_fields=("rustfs_bucket","rustfs_upload_temp_bucket","rustfs_upload_safe_bucket",
            "rustfs_upload_quarantine_bucket")
        buckets={field:getattr(storage,field) for field in bucket_fields}
        credentials=(storage.rustfs_access_key,storage.rustfs_secret_key,storage.rustfs_session_token)
        assert all(credentials)

        @asynccontextmanager
        async def runtime(directory):
            async with isolated_runtime(directory) as resources:
                settings,processes,_,_,_=resources
                settings.storage=storage.model_copy(update={
                    "artifact_root_dir":settings.storage.artifact_root_dir})
                processes.env=child_environment(settings)
                yield resources
                # Inspect real objects before fixture cleanup, including the
                # original request/response, not just presence of URI strings.
                facts={}
                for field,name in buckets.items():
                    entries=admin.list_objects_v2(Bucket=name).get("Contents",[])
                    facts[field]=[]
                    for entry in entries:
                        response=admin.get_object(Bucket=name,Key=entry["Key"])
                        try:
                            raw=response["Body"].read()
                        finally:
                            response["Body"].close()
                        facts[field].append({"key":entry["Key"],"size_bytes":len(raw),
                            "sha256":hashlib.sha256(raw).hexdigest()})
                assert facts["rustfs_upload_temp_bucket"]==[]
                assert facts["rustfs_upload_quarantine_bucket"]==[]
                safe=facts["rustfs_upload_safe_bucket"]
                assert len(safe)==1 and safe[0]["key"].startswith("api-docs/") and "/safe/" in safe[0]["key"]
                assert safe[0]["sha256"]==hashlib.sha256((tmp_path/"requirements.md").read_bytes()).hexdigest()
                receipts=[entry for entry in facts["rustfs_bucket"] if entry["key"].startswith("case-receipts/")]
                assert len(receipts)==2
                for phase in ("request","response"):
                    raw=(tmp_path/f"receipt-{phase}.json").read_bytes()
                    matching=[entry for entry in receipts if entry["key"].endswith("-"+phase+".json")]
                    assert len(matching)==1 and matching[0]["sha256"]==hashlib.sha256(raw).hexdigest()
                (tmp_path/"scoped-execution-objects.json").write_text(json.dumps({
                    "buckets":buckets,"objects":facts,"original_full_business_chain":True,
                    "production_api_and_worker":True,"controlled_http_model":True,
                    "postgres_mysql_runtime_maintenance_credentials":True,
                    "new_turn_routing_enabled":False,"credentials_persisted":False},indent=2),encoding="utf-8")

        # Same actual upload/review/activation/planning/Worker/approval/restarts/
        # receipt correction/terminal replay assertions as the original chain.
        await exercise_production_execution_cli(tmp_path,8,True,monkeypatch,runtime_factory=runtime)
        raw=service._rustfs_client()
        denied=[]
        for field,name in buckets.items():
            with pytest.raises(ClientError) as rejected:
                raw.put_object(Bucket=name,Key="foreign/forbidden.txt",Body=b"must-not-write")
            assert error_code(rejected.value)[1]==403
            denied.append(field)
        (tmp_path/"scoped-execution-denied.json").write_text(json.dumps({
            "foreign_write_denied_in_all_buckets":denied}),encoding="utf-8")
        for path in tmp_path.rglob("*"):
            if path.is_file():
                content=path.read_bytes()
                assert not any(value.encode() in content for value in credentials),(
                    "Temporary object credentials appeared in persisted evidence",path.name)
