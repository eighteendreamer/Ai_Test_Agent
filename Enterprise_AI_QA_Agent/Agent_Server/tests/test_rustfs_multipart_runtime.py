"""The original SDK transfer must clean its real owned multipart upload."""
from __future__ import annotations

import hashlib
import json

from boto3.s3.transfer import TransferConfig
from botocore.exceptions import ClientError
import pytest

from tests.test_rustfs_scoped_runtime import error_code, live, scoped_storage


def large_file(tmp_path,name):
    config=TransferConfig()
    assert config.multipart_threshold==config.multipart_chunksize==8*1024*1024
    path=tmp_path/name
    content=b"owned-multipart\n"*(config.multipart_threshold//16+1)
    assert len(content)>config.multipart_threshold
    path.write_bytes(content)
    return path,len(content),hashlib.sha256(content).hexdigest()


def observe_transfers(client):
    calls=[]
    def observe(http_response,parsed,model,**kwargs):
        if model.name in {"CreateMultipartUpload","UploadPart","CompleteMultipartUpload","AbortMultipartUpload"}:
            calls.append({"operation":model.name,"status":http_response.status_code})
    client.meta.events.register("after-call.s3",observe)
    return calls


@live
@pytest.mark.asyncio
async def test_original_large_file_uses_real_multipart_with_scoped_sts(tmp_path):
    async with scoped_storage(tmp_path) as (service,admin,bucket):
        path,size,digest=large_file(tmp_path,"completed.bin")
        calls=observe_transfers(service._rustfs_client())
        stored=await service.store_uploaded_file(path=path,object_prefix="",object_name="owned/completed.bin")
        raw=(await service.read_object_uri(stored["uri"]))["content"]
        assert len(raw)==size==stored["size_bytes"] and hashlib.sha256(raw).hexdigest()==digest
        head=admin.head_object(Bucket=bucket,Key="owned/completed.bin")
        assert head["ETag"].strip('"').endswith("-2")
        assert sum(call["operation"]=="UploadPart" and call["status"]==200 for call in calls)==2
        assert {"operation":"CompleteMultipartUpload","status":200} in calls
        assert admin.list_multipart_uploads(Bucket=bucket).get("Uploads",[])==[]
        assert not path.exists()
        (tmp_path/"multipart-completed.json").write_text(json.dumps({
            "size_bytes":size,"sha256":digest,"calls":calls,"unfinished_uploads":0,
            "original_local_removal_after_success":True},indent=2),encoding="utf-8")


@live
@pytest.mark.asyncio
async def test_original_failed_multipart_aborts_its_real_upload_under_scoped_sts(tmp_path):
    async with scoped_storage(tmp_path) as (service,admin,bucket):
        path,size,digest=large_file(tmp_path,"interrupted.bin")
        client=service._rustfs_client()
        calls=observe_transfers(client)
        def interrupt(params,**kwargs):
            if params["PartNumber"]==2:
                raise RuntimeError("owned multipart part two interrupted")
        client.meta.events.register("before-parameter-build.s3.UploadPart",interrupt)
        with pytest.raises(RuntimeError,match="owned multipart part two interrupted"):
            await service.store_uploaded_file(path=path,object_prefix="",object_name="owned/interrupted.bin")
        uploads=admin.list_multipart_uploads(Bucket=bucket).get("Uploads",[])
        aborts=[call["status"] for call in calls if call["operation"]=="AbortMultipartUpload"]
        (tmp_path/"multipart-interrupted.json").write_text(json.dumps({
            "size_bytes":size,"sha256":digest,"calls":calls,"unfinished_uploads":len(uploads),
            "fault":"before original SDK second UploadPart parameter build; no network replacement",
            "local_file_preserved":path.is_file()},indent=2),encoding="utf-8")
        assert {"operation":"CreateMultipartUpload","status":200} in calls
        assert aborts==[204]
        assert uploads==[]
        assert path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest()==digest
        with pytest.raises(ClientError) as absent:
            admin.head_object(Bucket=bucket,Key="owned/interrupted.bin")
        assert error_code(absent.value)[1]==404


@live
@pytest.mark.asyncio
async def test_scoped_session_cannot_abort_foreign_prefix_upload(tmp_path):
    async with scoped_storage(tmp_path) as (service,admin,bucket):
        created=admin.create_multipart_upload(Bucket=bucket,Key="foreign/retained.bin")
        identity=created["UploadId"]
        try:
            with pytest.raises(ClientError) as denied:
                service._rustfs_client().abort_multipart_upload(Bucket=bucket,
                    Key="foreign/retained.bin",UploadId=identity)
            assert error_code(denied.value)[1]==403
            original=admin.list_multipart_uploads(Bucket=bucket).get("Uploads",[])
            assert [item["UploadId"] for item in original]==[identity]
            (tmp_path/"multipart-foreign-denied.json").write_text(json.dumps({
                "foreign_abort_status":403,"foreign_upload_preserved":True}),encoding="utf-8")
        finally:
            admin.abort_multipart_upload(Bucket=bucket,Key="foreign/retained.bin",UploadId=identity)
