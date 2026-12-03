"""Real short-lived S3 credentials exercise only owned bucket/prefix rights."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from uuid import uuid4

import boto3
from botocore.config import Config
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.credentials import Credentials
from botocore.exceptions import ClientError
import httpx
import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.core.config import StorageConfig, get_settings
from src.runtime.framework_object_backup import backup_framework_objects, restore_framework_objects
from src.schemas.framework_model_call import FrameworkModelObject

live=pytest.mark.skipif(os.getenv("RUN_LIVE_RUSTFS_TESTS")!="1",
    reason="requires existing authorized RustFS; owns UUID bucket and short-lived restricted STS session")


def error_code(exc):
    return exc.response.get("Error",{}).get("Code"),exc.response.get("ResponseMetadata",{}).get("HTTPStatusCode")


def observe_scope_http(client, directory):
    """Retain SDK boundary facts even when a later scope probe disconnects.

    Reference: test_rustfs_multipart_runtime.observe_transfers; botocore's
    after-call/after-call-error events. No request, body or credentials persist.
    """
    observations=[]

    def save(row):
        observations.append(row)
        (directory/"scoped-http-observations.json").write_text(
            json.dumps(observations,indent=2),encoding="utf-8")

    def observed(http_response,parsed,model,**kwargs):
        save({"operation":model.name,"status":http_response.status_code,
            "headers":{key.lower():value for key,value in http_response.headers.items()
                if key.lower() in {"connection","content-length","transfer-encoding"}},
            "retry_attempts":parsed.get("ResponseMetadata",{}).get("RetryAttempts")})

    def failed(exception,event_name,**kwargs):
        save({"operation":event_name.rsplit(".",1)[-1],"transport_error":type(exception).__name__})

    client.meta.events.register("after-call.s3",observed)
    client.meta.events.register("after-call-error.s3",failed)


def iam_request(settings,method,path,payload=None,*,expected=(200,204)):
    scheme="https" if settings.storage.rustfs_secure else "http"
    url=scheme+"://"+settings.storage.rustfs_endpoint+"/rustfs/admin/v3/"+path
    content=json.dumps(payload).encode() if payload is not None else b""
    request=AWSRequest(method=method,url=url,data=content,headers={"Content-Type":"application/json"})
    S3SigV4Auth(Credentials(settings.storage.rustfs_access_key,settings.storage.rustfs_secret_key),
        "s3","us-east-1").add_auth(request)
    response=httpx.request(method,url,headers=dict(request.headers),content=content,timeout=10)
    if response.status_code not in expected:
        # Admin payloads/responses may contain credentials. Keep only the
        # operation/status in failure output, never a raw request/response.
        raise RuntimeError(f"Owned IAM {method} {path.split('?')[0]} failed with HTTP {response.status_code}")
    return response


@asynccontextmanager
async def scoped_storage(tmp_path, *, runtime_uploads=False, object_patterns=()):
    settings=get_settings().model_copy(deep=True)
    settings.storage.rustfs_endpoint=os.getenv("QA_LIVE_RUSTFS_ENDPOINT",settings.storage.rustfs_endpoint)
    bucket="qa-f586-"+uuid4().hex
    settings.storage.rustfs_bucket=bucket
    root=ArtifactStorageService(settings)
    admin=root._rustfs_client()
    bucket_patterns={bucket:["owned/*",*object_patterns]}
    if runtime_uploads:
        bucket_patterns[bucket].append("case-receipts/*")
        for field,stage in (("rustfs_upload_temp_bucket","temp"),("rustfs_upload_safe_bucket","safe"),
            ("rustfs_upload_quarantine_bucket","quarantine")):
            name="qa-f586-"+uuid4().hex
            setattr(settings.storage,field,name)
            bucket_patterns[name]=["api-docs/*/"+stage+"/*"]
    created_buckets=[]
    sts=None
    raw=None
    service=None
    user="qa_f586_"+uuid4().hex
    user_secret=secrets.token_urlsafe(32)
    policy_name="qa_f586_"+uuid4().hex
    user_created=policy_created=attached=False
    try:
        for name in bucket_patterns:
            admin.create_bucket(Bucket=name)
            created_buckets.append(name)
        admin.put_object(Bucket=bucket,Key="owned/original.json",Body=b'{"original":true}',ContentType="application/json")
        admin.put_object(Bucket=bucket,Key="foreign/retained.json",Body=b'{"foreign":true}',ContentType="application/json")
        object_actions=["s3:GetObject","s3:PutObject","s3:DeleteObject","s3:AbortMultipartUpload"]
        policy={"Version":"2012-10-17","Statement":[
            {"Effect":"Allow","Action":["s3:ListBucket"],
                "Resource":["arn:aws:s3:::"+name for name in bucket_patterns]},
            {"Effect":"Allow","Action":object_actions,
                "Resource":["arn:aws:s3:::"+name+"/"+pattern for name,patterns in bucket_patterns.items()
                    for pattern in patterns]}]}
        parent_policy={"Version":"2012-10-17","Statement":[
            {"Effect":"Allow","Action":["s3:ListBucket"],
                "Resource":["arn:aws:s3:::"+name for name in bucket_patterns]},
            {"Effect":"Allow","Action":object_actions,
                "Resource":["arn:aws:s3:::"+name+"/*" for name in bucket_patterns]}]}
        iam_request(settings,"PUT","add-user?accessKey="+user,{"secretKey":user_secret,"status":"enabled"})
        user_created=True
        iam_request(settings,"PUT","add-canned-policy?name="+policy_name,parent_policy)
        policy_created=True
        iam_request(settings,"POST","idp/builtin/policy/attach",{"policies":[policy_name],"user":user})
        attached=True
        scheme="https" if settings.storage.rustfs_secure else "http"
        endpoint=scheme+"://"+settings.storage.rustfs_endpoint
        options={"endpoint_url":endpoint,"region_name":"us-east-1",
            "config":Config(signature_version="s3v4",retries={"max_attempts":0},
                connect_timeout=5,read_timeout=10)}
        sts=boto3.session.Session().client("sts",aws_access_key_id=user,aws_secret_access_key=user_secret,**options)
        # The fixed server's own STS SDK conformance test uses this role identity;
        # the inline session policy is the actual resource boundary.
        assumed=sts.assume_role(RoleArn="arn:aws:iam::123456789012:role/test",
            RoleSessionName="qa-scoped-"+uuid4().hex[:12],DurationSeconds=900,Policy=json.dumps(policy))
        credentials=assumed["Credentials"]
        raw=boto3.session.Session().client("s3",aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"],aws_session_token=credentials["SessionToken"],
            **{**options,"config":Config(signature_version="s3v4",s3={"addressing_style":"path"},
                retries={"max_attempts":0},connect_timeout=5,read_timeout=10)})
        observe_scope_http(raw,tmp_path)
        response=raw.get_object(Bucket=bucket,Key="owned/original.json")
        try:
            assert response["Body"].read()==b'{"original":true}'
        finally:
            response["Body"].close()
        outcomes={}
        for name,action in [
            ("foreign_get",lambda:raw.get_object(Bucket=bucket,Key="foreign/retained.json")),
            ("foreign_put",lambda:raw.put_object(Bucket=bucket,Key="foreign/unallowed.json",Body=b"must-not-write")),
            ("foreign_delete",lambda:raw.delete_object(Bucket=bucket,Key="foreign/retained.json")),
            ("bucket_policy_read",lambda:raw.get_bucket_policy(Bucket=bucket)),
        ]:
            try:
                returned=action()
                if "Body" in returned:
                    returned["Body"].close()
                outcomes[name]={"allowed":True}
            except ClientError as exc:
                code,status=error_code(exc)
                outcomes[name]={"allowed":False,"status":status,"code":code}
        (tmp_path/"raw-scope-result.json").write_text(json.dumps(outcomes,indent=2),encoding="utf-8")
        assert all(v.get("status")==403 for v in outcomes.values()),outcomes
        # Fixed RustFS list_buckets_iam_filter_test.rs proves 200 with filtered
        # IAM-visible buckets; the security contract is no foreign bucket name.
        visible=[entry["Name"] for entry in raw.list_buckets().get("Buckets",[])]
        assert sorted(visible)==sorted(bucket_patterns),"Scoped session listed a bucket outside the declared identity"
        runtime=settings.model_copy(deep=True)
        runtime.storage=runtime.storage.model_copy(update={
            "rustfs_access_key":credentials["AccessKeyId"],"rustfs_secret_key":credentials["SecretAccessKey"],
            "rustfs_session_token":credentials["SessionToken"]})
        service=ArtifactStorageService(runtime)
        # Persist policy/result evidence only. Never serialize STS credentials.
        (tmp_path/"scoped-policy.json").write_text(json.dumps({
            "policy":policy,"expiration":credentials["Expiration"].isoformat(),
            "owned_buckets":list(bucket_patterns),
            "raw_sdk_allowed_read":True,"raw_sdk_foreign_get_put_delete_and_policy_read_denied":True,
            "bucket_listing_filtered_to_owned_bucket":True,
            "server_reference":"rustfs 1.0.0-rc.3 / 1aae6803739a5bac67e0d702ac46d43f09fb06dd",
            "external_targets":False},indent=2),encoding="utf-8")
        yield service,admin,bucket
    finally:
        if service is not None:
            await service.close()
        if sts is not None:
            sts.close()
        try:
            if attached:
                iam_request(settings,"POST","idp/builtin/policy/detach",{"policies":[policy_name],"user":user})
            if user_created:
                iam_request(settings,"DELETE","remove-user?accessKey="+user)
                iam_request(settings,"GET","user-info?accessKey="+user,expected=(404,))
            if policy_created:
                iam_request(settings,"DELETE","remove-canned-policy?name="+policy_name)
                assert policy_name not in iam_request(settings,"GET","list-canned-policies").json()
            if raw is not None and user_created:
                with pytest.raises(ClientError) as revoked:
                    raw.get_object(Bucket=bucket,Key="owned/original.json")
                assert error_code(revoked.value)[1]==403
        finally:
            if raw is not None:
                raw.close()
            # Only this test's newly created UUID bucket, never a shared bucket.
            multipart_cleanup_count=0
            for name in reversed(created_buckets):
                assert name.startswith("qa-f586-") and len(name)==40
                for page in admin.get_paginator("list_multipart_uploads").paginate(Bucket=name):
                    for upload in page.get("Uploads",[]):
                        admin.abort_multipart_upload(Bucket=name,Key=upload["Key"],UploadId=upload["UploadId"])
                        multipart_cleanup_count+=1
                paginator=admin.get_paginator("list_objects_v2")
                for page in paginator.paginate(Bucket=name):
                    for value in page.get("Contents",[]):
                        admin.delete_object(Bucket=name,Key=value["Key"])
                admin.delete_bucket(Bucket=name)
            await root.close()
        (tmp_path/"scoped-bucket-cleanup.json").write_text(json.dumps({
            "owned_bucket_removed":True,"owned_bucket_count":len(created_buckets),
            "owned_multipart_uploads_removed_by_fixture":multipart_cleanup_count,
            "temporary_session_expires_automatically":True,
            "owned_IAM_user_and_policy_removed":True,"derived_session_revoked_after_parent_removal":True,
            "temporary_credentials_persisted":False}),encoding="utf-8")


@live
@pytest.mark.asyncio
async def test_same_named_browser_files_keep_their_original_bytes_in_one_dispatch(tmp_path):
    scope = {"session_id": "same-session", "turn_id": "same-dispatch", "tool_key": "browser-control"}
    prefix = "/".join(scope.values())
    original_html = [b'<span id="count">1</span>', b'<span id="count">0</span>']
    async with scoped_storage(tmp_path, object_patterns=(f"{prefix}/*",)) as (service, admin, bucket):
        locations = [tmp_path / "other-browser-root" / engine / "page.html" for engine in ("chromium", "firefox")]
        for path, content in zip(locations, original_html, strict=True):
            assert not path.resolve().is_relative_to(service._artifact_root)
            path.parent.mkdir(parents=True)
            path.write_bytes(content)
        async def publish(path):
            result = await service.store_output_artifacts(
                {"artifacts": [{"type": "html", "path": str(path)}]}, **scope)
            return result["artifacts"][0]["uri"]

        first, second = [await publish(path) for path in locations]
        observed = [(await service.read_object_uri(uri))["content"] for uri in (first, second)]
        assert observed == original_html, (first, second)
        assert first != second and all(uri.startswith(f"rustfs://{bucket}/{prefix}/") for uri in (first, second))
        # Regenerate this fixture's source to test key stability even when
        # the configured delivery policy removes the local copy.
        locations[0].write_bytes(original_html[0])
        assert await publish(locations[0]) == first
        assert (await service.read_object_uri(second))["content"] == original_html[1]

        legacy_key = f"{prefix}/page.html"
        admin.put_object(Bucket=bucket, Key=legacy_key, Body=b"legacy-original", ContentType="text/html")
        assert (await service.read_object_uri(f"rustfs://{bucket}/{legacy_key}"))["content"] == b"legacy-original"
        (tmp_path / "same-named-browser-objects.json").write_text(json.dumps({
            "object_names": [uri.removeprefix(f"rustfs://{bucket}/") for uri in (first, second)],
            "read_sha256": [hashlib.sha256(content).hexdigest() for content in observed],
            "legacy_read_unchanged": True,
        }, indent=2), encoding="utf-8")


@live
@pytest.mark.asyncio
async def test_original_storage_uses_real_restricted_temporary_credentials_for_objects_and_restore(tmp_path):
    async with scoped_storage(tmp_path) as (service,admin,bucket):
        original="rustfs://"+bucket+"/owned/original.json"
        assert (await service.read_object_uri(original))["content"]==b'{"original":true}'
        stored=await service.store_uploaded_bytes(content=b"owned-output",filename="result.txt",object_prefix="owned",
            content_type="text/plain")
        assert (await service.read_object_uri(stored["uri"]))["content"]==b"owned-output"
        local=tmp_path/"streamed.txt"
        local.write_bytes(b"owned-file-output")
        file_result=await service.store_uploaded_file(path=local,object_prefix="",object_name="owned/streamed.txt")
        assert (await service.read_object_uri(file_result["uri"]))["content"]==b"owned-file-output"
        copied=await service.copy_object_uri(stored["uri"],bucket_name=bucket,object_name="owned/copied.txt")
        moved=await service.move_object_uri(copied["uri"],bucket_name=bucket,object_name="owned/moved.txt")
        assert (await service.read_object_uri(moved["uri"]))["content"]==b"owned-output"
        reference=FrameworkModelObject(storage_uri=original,
            sha256=hashlib.sha256(b'{"original":true}').hexdigest(),size_bytes=len(b'{"original":true}'))
        archive=tmp_path/"owned-objects.zip"
        identity=await backup_framework_objects(service,[reference],archive)
        await service.delete_object_uri(original)
        assert await restore_framework_objects(service,archive,identity)=={"created":1,"existing":0}
        assert await restore_framework_objects(service,archive,identity)=={"created":0,"existing":1}
        with pytest.raises(RuntimeError):
            await service.store_uploaded_bytes(content=b"denied",filename="denied.txt",object_prefix="foreign")
        response=admin.get_object(Bucket=bucket,Key="foreign/retained.json")
        try:
            assert response["Body"].read()==b'{"foreign":true}'
        finally:
            response["Body"].close()
        (tmp_path/"scoped-runtime-result.json").write_text(json.dumps({
            "original_storage_read_put_delete":True,"original_backup_and_conditional_restore":True,
            "original_file_upload_copy_move":True,
            "foreign_write_denied":True,"foreign_original_preserved":True,
            "credentials_persisted":False}),encoding="utf-8")


def test_temporary_object_token_uses_original_nested_storage_configuration(monkeypatch):
    config=StorageConfig(rustfs_session_token="fixture-session-token")
    assert config.rustfs_session_token=="fixture-session-token"
    monkeypatch.setenv("STORAGE__RUSTFS_SESSION_TOKEN","fixture-session-token")
    assert get_settings.__wrapped__().storage.rustfs_session_token=="fixture-session-token"
    assert "fixture-session-token" not in repr(config)


@live
@pytest.mark.asyncio
async def test_original_object_cli_consumes_scoped_token_in_independent_process(tmp_path):
    async with scoped_storage(tmp_path) as (service,admin,bucket):
        uri="rustfs://"+bucket+"/owned/original.json"
        value={"storage_uri":uri,"sha256":hashlib.sha256(b'{"original":true}').hexdigest(),
            "size_bytes":len(b'{"original":true}')}
        references=tmp_path/"references.json"
        references.write_text(json.dumps([value]),encoding="utf-8")
        archive=tmp_path/"cli-objects.zip"
        identity=tmp_path/"cli-reference.json"
        environment={key:value for key,value in os.environ.items() if key.upper().split("__")[0]!="STORAGE"}
        environment["STORAGE"]=service._settings.storage.model_dump_json()

        async def cli(label,*arguments):
            result=await asyncio.to_thread(subprocess.run,
                [sys.executable,"-m","src.cli.framework_object_backup",*arguments],
                env=environment,cwd=Path(__file__).resolve().parents[1],capture_output=True,timeout=45)
            (tmp_path/(label+".stdout")).write_bytes(result.stdout)
            (tmp_path/(label+".stderr")).write_bytes(result.stderr)
            assert result.returncode==0,(result.stdout,result.stderr)
            return json.loads(result.stdout)

        dumped=await cli("dump","dump","--objects",str(references),"--archive",str(archive),"--reference",str(identity))
        assert dumped["object_count"]==1
        await service.delete_object_uri(uri)
        assert await cli("restore","restore","--archive",str(archive),"--reference",str(identity))=={
            "created":1,"existing":0}
        assert await cli("restore-existing","restore","--archive",str(archive),"--reference",str(identity))=={
            "created":0,"existing":1}
        assert (await service.read_object_uri(uri))["content"]==b'{"original":true}'
        (tmp_path/"scoped-cli-result.json").write_text(json.dumps({
            "independent_original_cli_dump_restore":True,"original_uri_bytes_preserved":True,
            "repeat_restore_no_overwrite":True,"credentials_persisted":False}),encoding="utf-8")
