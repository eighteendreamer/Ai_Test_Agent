"""ToolJob descriptors and database rows cannot stand in for original RustFS bytes."""
from copy import deepcopy
import hashlib
import os
from uuid import uuid4

import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.runtime.framework_runtime_results import FrameworkRuntimeResults
from tests.test_framework_approval_result_reconstruction import (
    harness, checkpoint_harness, projection_harness, fresh_runtime_harness, prepared_approval_runtime,
    approval_asset_gap, read_original as read_approval,
)
from tests.test_framework_message_result_reconstruction import message_asset_gap, read_original as read_message


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.getenv("QA_RUN_LIVE_RUSTFS_TESTS") != "1",
    reason="requires existing RustFS and a fixture-owned bucket")]


@pytest.fixture(autouse=True)
def terminal_storage(fresh_runtime_harness):
    h = fresh_runtime_harness
    bucket = "terminal-" + uuid4().hex
    h.settings.storage.rustfs_bucket = bucket
    h.terminal_storage = ArtifactStorageService(h.settings)
    client = h.terminal_storage._rustfs_client()
    client.create_bucket(Bucket=bucket)
    try:
        yield
    finally:
        try:
            keys = [item["Key"] for item in client.list_objects_v2(Bucket=bucket).get("Contents", [])]
            assert all(key.startswith(f"{h.session_id}/{h.binding.turn_id}/") for key in keys)
            for key in keys:
                client.delete_object(Bucket=bucket, Key=key)
            assert client.list_objects_v2(Bucket=bucket)["KeyCount"] == 0
            client.delete_bucket(Bucket=bucket)
        finally:
            h.terminal_storage.close_sync()


async def change_original_bytes(h, job_id):
    job = await h.jobs.get_job(job_id)
    descriptor, = job.output_payload["artifacts"]
    artifact, = await h.jobs.list_artifacts(tool_job_id=job_id)
    uri = descriptor["path"]
    assert uri == artifact.path and uri.startswith(f"rustfs://{h.settings.storage.rustfs_bucket}/")
    assert descriptor["sha256"] == artifact.metadata["sha256"] == hashlib.sha256(b"{}").hexdigest()
    stored = await h.terminal_storage.read_object_uri(uri)
    assert stored["content"] == b"{}"
    await h.terminal_storage.store_uploaded_bytes(content=b"[]", filename="changed.json", object_prefix="",
        bucket_name=stored["bucket"], object_name=stored["object_name"], content_type=stored["content_type"])
    assert (await h.terminal_storage.read_object_uri(uri))["content"] == b"[]"
    assert await h.jobs.get_job(job_id) == job
    assert await h.jobs.list_artifacts(tool_job_id=job_id) == [artifact]


@pytest.mark.parametrize("message_asset_gap", ["attachments"], indirect=True)
async def test_message_seal_rechecks_external_bytes_after_read(message_asset_gap, monkeypatch):
    h = message_asset_gap
    before = h.stages.get(h.initial_task_id, h.session_id)
    effects = deepcopy(h.effects)
    read = FrameworkRuntimeResults.read_completed_message
    reads = []

    async def read_then_change(*args, **kwargs):
        original = await read(*args, **kwargs)
        assert original.runtime_result == h.oracle
        await change_original_bytes(h, h.oracle.state["tool_results"][0]["job_id"])
        reads.append(original)
        return original

    monkeypatch.setattr(FrameworkRuntimeResults, "read_completed_message", read_then_change)
    successor = await h.tasks.ensure_framework_message_recovery(h.owner.id,
        native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
    assert len(reads) == 1 and successor is None
    assert h.stages.get(h.initial_task_id, h.session_id) == before
    assert not [task for task in await h.tasks.list_session(h.session_id) if task.parent_task_id == h.owner.id]
    assert h.effects == effects
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="RustFS ToolArtifact bytes"):
        await read_message(h)


@pytest.mark.parametrize("prepared_approval_runtime", [
    {"ordinary_after_approval": True, "transcript_lifecycle": True},
    {"tool_key": "api-tester", "approved_object": True},
], ids=["ordinary", "approved"], indirect=True)
async def test_approval_reader_rechecks_external_bytes(approval_asset_gap, monkeypatch):
    h = approval_asset_gap
    before = h.stages.get(h.initial_task_id, h.session_id)
    effects, requests = deepcopy(h.effects), len(h.adapter_requests)
    result = await read_approval(h, monkeypatch)
    assert result.runtime_result.model_dump(mode="json") == h.oracle.model_dump(mode="json")
    await change_original_bytes(h, h.oracle.state["tool_results"][-1]["job_id"])
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="RustFS ToolArtifact bytes"):
        await read_approval(h, monkeypatch)
    assert h.stages.get(h.initial_task_id, h.session_id) == before
    assert h.effects == effects and len(h.adapter_requests) == requests


@pytest.mark.parametrize("prepared_approval_runtime", [
    {"tool_key": "api-tester", "approved_object": True, "ordinary_after_approval": True,
        "transcript_lifecycle": True},
], indirect=True)
@pytest.mark.parametrize("change", [False, True], ids=["intact", "changed"])
async def test_approval_admission_rechecks_objects_before_sealing(approval_asset_gap, monkeypatch, change):
    from tests.test_framework_approval_asset_gap_recovery import (
        test_owned_reconciliation_seals_original_and_delivers_only_finalization,
    )

    h = approval_asset_gap
    if not change:
        await test_owned_reconciliation_seals_original_and_delivers_only_finalization(h, monkeypatch)
        return
    reconciler = await h.tasks.ensure_framework_reconciliation(h.a.id)
    claimed = await h.tasks.claim(reconciler.id, worker_id="object-seal", expected_binding=h.binding)
    await h.tasks.begin(claimed, resource_id="object-seal", fencing_token=9)
    before = h.stages.get(h.initial_task_id, h.session_id)
    effects, requests = deepcopy(h.effects), len(h.adapter_requests)
    read = FrameworkRuntimeResults.read_completed_approval
    reads = []

    async def read_then_change(*args, **kwargs):
        original = await read(*args, **kwargs)
        assert original.runtime_result.model_dump(mode="json") == h.oracle.model_dump(mode="json")
        await change_original_bytes(h, h.proposals["A"].job.id)
        reads.append(original)
        return original

    monkeypatch.setattr(FrameworkRuntimeResults, "read_completed_approval", read_then_change)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="RustFS ToolArtifact bytes"):
        await h.runtime.reconcile_framework_task(claimed, tasks=h.tasks)
    assert len(reads) == 1 and h.stages.get(h.initial_task_id, h.session_id) == before
    assert not [task for task in await h.tasks.list_session(h.session_id) if task.parent_task_id == claimed.id]
    assert h.effects == effects and len(h.adapter_requests) == requests
