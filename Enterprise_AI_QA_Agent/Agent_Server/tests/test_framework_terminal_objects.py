"""ToolJob descriptors and database rows cannot stand in for original RustFS bytes."""
import asyncio
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import os
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes.sessions import router
from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from src.runtime.framework_runtime_results import FrameworkRuntimeResults
from tests.test_framework_approval_pause_lifecycle import paused_application_material, freeze_original_pause_application
from tests.test_framework_approval_result_reconstruction import (
    harness, checkpoint_harness, projection_harness, fresh_runtime_harness, prepared_approval_runtime,
    approval_asset_gap, read_original as read_approval,
)
from tests.test_framework_message_result_reconstruction import message_asset_gap, read_original as read_message


pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(os.getenv("QA_RUN_LIVE_RUSTFS_TESTS") != "1",
    reason="requires existing RustFS and a fixture-owned bucket")]


@pytest.fixture(autouse=True)
def terminal_storage(fresh_runtime_harness):
    with terminal_bucket(fresh_runtime_harness):
        yield


@contextmanager
def terminal_bucket(h):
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


@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}, "ordinary_before_approval": True,
        "transcript_lifecycle": True},
], indirect=True)
@pytest.mark.parametrize("paused_application_material", [
    {"unprojected": True, "approved_object": True},
], indirect=True)
@pytest.mark.parametrize("boundary", ["read", "freeze", "load"])
@pytest.mark.parametrize("source", ["ordinary", "approved"])
async def test_paused_material_rechecks_original_object_bytes(paused_application_material, boundary, source):
    h = paused_application_material
    owner = h.pause_producer.runtime_owner
    results = FrameworkRuntimeResults(h.tasks)
    continuation = h.runtime._framework_approval_continuation
    stage = h.stages.get(h.initial_task_id, h.session_id)
    raw = stage.source_manifest["paused_runtime_result_asset"]

    async def read():
        if boundary == "freeze":
            return await freeze_original_pause_application(h)
        if boundary == "load":
            return await results.load_paused(owner, continuation=continuation)
        return await results.read_paused_original(h.binding, owner.task_id, raw, continuation=continuation)

    assert (await read()).model_dump(mode="json") == raw
    effects, requests = deepcopy(h.effects), len(h.adapter_requests)
    before = await h.tasks.get(owner.task_id)
    await change_original_bytes(h, h.ordinary_jobs[0] if source == "ordinary" else h.proposals["A"].job.id)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="RustFS ToolArtifact bytes"):
        await read()
    assert h.stages.get(h.initial_task_id, h.session_id) == stage
    assert await h.tasks.get(owner.task_id) == before
    assert h.effects == effects and len(h.adapter_requests) == requests


@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}},
], indirect=True)
@pytest.mark.parametrize("paused_application_material", [
    {"unprojected": True, "approved_object": True},
], indirect=True)
async def test_pause_object_io_releases_locks_and_rechecks_the_same_artifact_row(
    paused_application_material, monkeypatch,
):
    h = paused_application_material
    owner = h.pause_producer.runtime_owner
    stage = h.stages.get(h.initial_task_id, h.session_id)
    artifact, = await h.jobs.list_artifacts(tool_job_id=h.proposals["A"].job.id)
    reads = change_artifact_row_after_hash(h, owner, artifact, monkeypatch)
    with pytest.raises(FrameworkMessageStageRecoveryRequired, match="changed during object verification"):
        await freeze_original_pause_application(h)
    assert reads == [artifact.path]
    assert h.stages.get(h.initial_task_id, h.session_id) == stage


def change_artifact_row_after_hash(h, owner, artifact, monkeypatch, *, observe_renewal=False):
    from threading import Event
    from src.infrastructure.postgres_runtime import postgres_connect
    from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction, runtime_owner_table

    original = ArtifactStorageService.read_object_sha256_sync
    reads = []
    reading, renewed = Event(), Event()
    if observe_renewal:
        renew = h.tasks.renew_framework_execution

        async def observe(task, lease_seconds):
            during_read = reading.is_set() and task.id == owner.task_id
            result = await renew(task, lease_seconds)
            if during_read and result:
                renewed.set()
            return result

        monkeypatch.setattr(h.tasks, "renew_framework_execution", observe)

    def change_row_after_hash(storage, uri):
        digest = original(storage, uri)
        reads.append(uri)
        if uri != artifact.path:
            return digest
        if observe_renewal:
            reading.set()
            assert renewed.wait(5), "The real owner heartbeat could not renew during object verification"
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            # Serialize with other heartbeats in the production Session -> owner order.
            configure_runtime_owner_transaction(cur, h.settings)
            cur.execute(f"SELECT id FROM {h.tasks._session_table} WHERE id=%s FOR UPDATE", (h.session_id,))
            assert cur.fetchone()["id"] == h.session_id
            cur.execute(f"SELECT * FROM {runtime_owner_table(h.settings)} WHERE binding_id=%s FOR UPDATE NOWAIT",
                (h.binding.binding_id,))
            assert cur.fetchone()["task_id"] == owner.task_id
            table = h.settings.database.postgres_tool_artifact_table
            cur.execute(f"SELECT id FROM {table} WHERE id=%s FOR UPDATE NOWAIT", (artifact.id,))
            assert cur.fetchone()["id"] == artifact.id
            cur.execute(f"UPDATE {table} SET created_at=created_at+interval '1 second' WHERE id=%s", (artifact.id,))
            assert cur.rowcount == 1
        return digest

    monkeypatch.setattr(ArtifactStorageService, "read_object_sha256_sync", change_row_after_hash)
    return reads


@pytest.mark.parametrize("prepared_approval_runtime", [
    {"harness_options": {"pause_requests_enabled": True}, "ordinary_before_approval": True,
        "transcript_lifecycle": True},
], indirect=True)
@pytest.mark.parametrize("paused_application_material", [
    {"approved_object": True, "final_tool": True},
], indirect=True)
@pytest.mark.parametrize("boundary", [
    "admission", "missing_slots", "later_copy", "concurrent", "begin", "graph_input", "intact",
])
async def test_public_resume_verifies_objects_before_each_new_grant(
    paused_application_material, boundary, monkeypatch,
):
    from src.runtime.framework_message_stages import FrameworkMessageStages
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities

    h = paused_application_material
    h.dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(h.binding.dependency_lock_sha256, True))
    await h.tasks.finish(h.pause_producer, status="paused", result_status="paused")
    app = FastAPI()
    app.state.session_service, app.state.agent_task_dispatcher, app.state.settings = h.sessions, h.dispatcher, h.settings
    app.include_router(router)
    stage = h.stages.get(h.initial_task_id, h.session_id)
    effects, requests = deepcopy(h.effects), len(h.adapter_requests)
    snapshot = await h.store.get_latest_snapshot(h.session_id)
    assert snapshot.graph_state["pending_turn"]["native_pause"]["boundary"] == "before_model"
    path, payload = f"/sessions/{h.session_id}/resume", {"client_request_id": "bound-object-resume"}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        if boundary in {"admission", "missing_slots", "later_copy"}:
            if boundary == "admission":
                await change_original_bytes(h, h.ordinary_jobs[0])
            elif boundary == "later_copy":
                await h.store.save_snapshot(h.session_id, snapshot.model_copy(update={
                    "id": str(uuid4()), "version": snapshot.version + 1}))
                latest = await h.store.get_latest_snapshot(h.session_id)
                assert latest.id != snapshot.id and latest.graph_state == snapshot.graph_state
            else:
                from src.infrastructure.postgres_runtime import postgres_connect

                assert snapshot.graph_state["tool_results"]
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"UPDATE {h.settings.database.postgres_snapshot_table} "
                        "SET graph_state=graph_state-'tool_results' WHERE id=%s", (snapshot.id,))
                    assert cur.rowcount == 1
            before = await h.tasks.list_session(h.session_id)
            response = await client.post(path, json=payload)
            assert response.status_code == 409, response.status_code
            assert await h.tasks.list_session(h.session_id) == before
            assert h.stages.get(h.initial_task_id, h.session_id) == stage
            return
        if boundary == "concurrent":
            from threading import Barrier
            from src.infrastructure.postgres_runtime import postgres_connect

            both_reading = Barrier(2, timeout=20)
            original = ArtifactStorageService.read_object_sha256_sync
            reads = []

            def simultaneous(storage, uri):
                reads.append(uri)
                both_reading.wait()
                return original(storage, uri)

            monkeypatch.setattr(ArtifactStorageService, "read_object_sha256_sync", simultaneous)
            first, second = await asyncio.gather(client.post(path, json=payload), client.post(path, json=payload))
            assert first.status_code == second.status_code == 202
            assert first.json()["task"]["id"] == second.json()["task"]["id"]
            assert len(reads) == 4 and len(set(reads)) == 2
            tasks = await h.tasks.list_session(h.session_id)
            successor, = [row for row in tasks if row.operation == "manual_resume"]
            assert successor.id == first.json()["task"]["id"]
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) AS n FROM {h.settings.database.postgres_task_outbox_table} "
                    "WHERE payload->>'task_id'=%s", (successor.id,))
                assert cur.fetchone()["n"] == 1
            return
        accepted = await client.post(path, json=payload)
        assert accepted.status_code == 202, accepted.text
        task_id = accepted.json()["task"]["id"]
        if boundary == "begin":
            await change_original_bytes(h, h.proposals["A"].job.id)
            duplicate = await client.post(path, json=payload)
            assert duplicate.status_code == 202 and duplicate.json()["task"]["id"] == task_id
        successor = await h.tasks.claim(task_id, worker_id="verify-resume", expected_binding=h.binding)
        await h.tasks.begin(successor, resource_id="verify-resume", fencing_token=5)
        if boundary == "graph_input":
            freeze = FrameworkMessageStages.freeze_pause_resume_graph_input

            async def change_before_input(*args, **kwargs):
                await change_original_bytes(h, h.ordinary_jobs[0])
                return await freeze(*args, **kwargs)

            monkeypatch.setattr(FrameworkMessageStages, "freeze_pause_resume_graph_input", change_before_input)
        monitor = asyncio.create_task(asyncio.Event().wait())
        try:
            if boundary == "intact":
                result = await h.sessions.execute_claimed_resume(successor, ownership_monitor=monitor)
                assert result.session.status.value == "completed"
                await h.tasks.finish(successor, status="completed", result_status="completed")
                assert h.effects == effects and len(h.adapter_requests) == requests + 1
                assert h.stages.get(h.initial_task_id, h.session_id).phase == "projected"
                return
            with pytest.raises(FrameworkMessageStageRecoveryRequired, match="RustFS ToolArtifact bytes"):
                await h.sessions.execute_claimed_resume(successor, ownership_monitor=monitor)
            saved = h.stages.get(h.initial_task_id, h.session_id)
            if boundary == "begin":
                assert saved == stage
            assert task_id not in saved.source_manifest.get("pause_resume_graph_inputs", {})
            assert await h.store.get_latest_snapshot(h.session_id) == snapshot
            assert h.effects == effects and len(h.adapter_requests) == requests
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)


@pytest.mark.parametrize("prepared_approval_runtime", [
    {"tool_key": "api-tester", "approved_object": True, "ordinary_before_approval": True,
        "transcript_lifecycle": True},
], indirect=True)
@pytest.mark.parametrize("source", ["ordinary", "approved", "artifact_row", "intact"])
async def test_approval_reentry_authenticates_objects_before_graph(prepared_approval_runtime, source, monkeypatch):
    from tests.test_framework_approval_continuation import claim_decision, receipt

    h = prepared_approval_runtime
    monitor = asyncio.create_task(asyncio.Event().wait())
    try:
        first = await claim_decision(h, key="B")
        await h.sessions.execute_claimed_approval(first, ownership_monitor=monitor)
        await h.tasks.finish(first, status="completed", result_status="waiting_approval")
        task = await claim_decision(h, key="A")
        before = h.stages.get(h.initial_task_id, h.session_id)
        effects, requests = deepcopy(h.effects), len(h.adapter_requests)
        settled = receipt(h, "B")
        assert settled.applied_at and len(effects) == 1
        if source == "intact":
            result = await h.sessions.execute_claimed_approval(task, ownership_monitor=monitor)
            assert result.session.status.value == "completed"
            assert [key for key, _ in h.effects] == ["B", "A"]
            assert len(h.adapter_requests) == requests + 1
            assert receipt(h, "A").applied_at and receipt(h, "B") == settled
            return
        if source == "artifact_row":
            artifact, = await h.jobs.list_artifacts(tool_job_id=h.proposals["B"].job.id)
            ordinary, = await h.jobs.list_artifacts(tool_job_id=h.ordinary_jobs[0])
            reads = change_artifact_row_after_hash(h, task.runtime_owner, artifact, monkeypatch, observe_renewal=True)
            error = "changed during object verification"
        else:
            await change_original_bytes(h, h.ordinary_jobs[0] if source == "ordinary" else h.proposals["B"].job.id)
            error = "RustFS ToolArtifact bytes"
        with pytest.raises(FrameworkMessageStageRecoveryRequired, match=error):
            await h.sessions.execute_claimed_approval(task, ownership_monitor=monitor)
        if source == "artifact_row":
            assert sorted(reads) == sorted([ordinary.path, artifact.path])
        assert h.stages.get(h.initial_task_id, h.session_id) == before
        assert receipt(h, "B") == settled and receipt(h, "A").applied_at is None
        assert (await h.jobs.get_job(h.proposals["A"].job.id)).status.value == "waiting_approval"
        assert h.effects == effects and len(h.adapter_requests) == requests
    finally:
        monitor.cancel()
        await asyncio.gather(monitor, return_exceptions=True)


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
