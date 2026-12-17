"""Versioned manifest reader binds the database inventory without widening v1."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.runtime.framework_database_backup_inventory import (
    FrameworkCheckpointInventory, FrameworkDatabaseBackupInventory, write_database_backup_inventory,
)
from src.runtime.framework_consistent_backup import FrameworkBackupObjectReference
from src.schemas.framework_model_call import FrameworkModelObject
from tests.test_framework_backup_manifest import _closure, _reference_models
from tests.test_runtime_binding_persistence import make_binding


async def manifest_files(tmp_path, *, task_activity_captured=True):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_object_backup import backup_framework_objects

    binding=make_binding('session','thread')
    closure=_closure(external=False).model_copy(update={'binding_fingerprint':binding.fingerprint,
        'latest_checkpoint_namespace':binding.checkpoint_namespace})
    model=FrameworkModelObject(storage_uri='rustfs://owned/second/request.json',
        sha256=hashlib.sha256(b'second-model').hexdigest(),size_bytes=len(b'second-model'))
    facts=FrameworkDatabaseBackupInventory(source_database='qa',checkpoint_schema='backup_test',
        observed_at=datetime.now(timezone.utc),database_snapshot='1:1:',source_tables={},table_presence={},
        session_ids=('session','second-session'),runtime_bindings=(binding,),artifact_sessions={},
        checkpoint_scopes=(FrameworkCheckpointInventory(thread_id='thread',checkpoint_namespace=binding.checkpoint_namespace,
            binding_id=binding.binding_id,checkpoint_parents={'checkpoint':None},blobs=(),writes=()),),
        model_evidence_objects=(FrameworkBackupObjectReference(binding_id='second',attempt_id='model-attempt',
        origin='call_request',reference=model),),tool_artifact_references=(),
        task_activity_captured=task_activity_captured, approval_activity_captured=True)
    inventory_sha=write_database_backup_inventory(tmp_path/'database-inventory.json',facts)
    refs=_reference_models()
    for filename,key in [('postgres.dump','postgres'),('mysql.sql','mysql'),('redis.zip','redis')]:
        content=key.encode()
        (tmp_path/filename).write_bytes(content)
        refs[key]=refs[key].model_copy(update={'archive_sha256':hashlib.sha256(content).hexdigest(),'size_bytes':len(content)})

    class Storage:
        async def read_object_uri(self,uri):
            return {'content':b'second-model','content_type':'application/json'}

    obj=await backup_framework_objects(Storage(),[model],tmp_path/'objects.zip')
    closure_bytes=closure.model_dump_json(indent=2).encode()
    (tmp_path/'closure.json').write_bytes(closure_bytes)
    manifest=FrameworkBackupManifest(schema_version=2,manifest_id='database-wide',captured_at=datetime.now(timezone.utc),
        postgres=refs['postgres'],mysql=refs['mysql'],redis=refs['redis'],closure=closure,
        closure_file='closure.json',closure_sha256=hashlib.sha256(closure_bytes).hexdigest(),
        database_inventory=facts,database_inventory_file='database-inventory.json',database_inventory_sha256=inventory_sha,
        object_archive=obj,object_archive_file='objects.zip')
    path=tmp_path/'manifest.json'
    write_backup_manifest(path,manifest)
    return path,manifest


@pytest.mark.asyncio
async def test_v2_manifest_uses_entire_database_object_inventory_and_verifies_its_file(tmp_path):
    from src.runtime.framework_backup_manifest import verify_backup_manifest

    path,manifest=await manifest_files(tmp_path)
    assert manifest.closure.model_evidence_objects==()
    assert manifest.external_object_uris==('rustfs://owned/second/request.json',)
    assert verify_backup_manifest(path).model_dump(mode='json')==manifest.model_dump(mode='json')
    original=(tmp_path/'database-inventory.json').read_bytes()
    (tmp_path/'database-inventory.json').write_bytes(original+b' ')
    with pytest.raises(ValueError,match='Database inventory file SHA-256'):
        verify_backup_manifest(path)


@pytest.mark.asyncio
async def test_retention_audit_reports_complete_database_inventory_closure(tmp_path):
    from src.runtime.framework_backup_retention_audit import audit_backup_retention

    path, _ = await manifest_files(tmp_path)
    report = audit_backup_retention(path)

    assert report.scope == "database_inventory"
    assert report.status == "complete"
    assert report.unresolved_parent_ids == ()
    assert report.issues == ()


@pytest.mark.asyncio
async def test_retention_audit_preserves_each_unfinished_model_attempt_without_dropping_same_ids(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention
    from src.runtime.framework_database_backup_inventory import FrameworkModelCallRetentionReference

    _,original=await manifest_files(tmp_path)
    now=datetime.now(timezone.utc)
    calls=tuple(FrameworkModelCallRetentionReference(binding_id=binding,attempt_id="same-attempt",
        owner_task_id="original-task",phase=phase,created_at=now,started_at=None,settled_at=None)
        for binding,phase in (("ready-binding","ready"),("sending-binding","invoking"),
            ("unknown-binding","unknown"),("finished-binding","completed")))
    facts=original.database_inventory.model_copy(update={"schema_version":3,
        "model_call_activity_captured":True,"model_call_references":calls})
    inventory_path=tmp_path/"model-retention-inventory.json"
    inventory_sha=write_database_backup_inventory(inventory_path,facts)
    manifest=FrameworkBackupManifest.model_validate({**original.model_dump(mode="json"),
        "database_inventory":facts.model_dump(mode="json"),"database_inventory_file":inventory_path.name,
        "database_inventory_sha256":inventory_sha})
    path=tmp_path/"model-retention-manifest.json"
    write_backup_manifest(path,manifest)
    before=path.read_bytes()
    report=audit_backup_retention(path)
    assert report.status=="complete" and report.model_call_activity_captured
    assert report.model_call_reference_count==4
    assert {(value.binding_id,value.attempt_id,value.phase) for value in report.preservation_model_calls}=={
        ("ready-binding","same-attempt","ready"),("sending-binding","same-attempt","invoking"),
        ("unknown-binding","same-attempt","unknown")}
    assert path.read_bytes()==before
    result=subprocess.run([sys.executable,"-m","src.cli.framework_backup_retention_audit",
        "--manifest",str(path)],capture_output=True,cwd=Path(__file__).resolve().parents[1],timeout=60)
    assert result.returncode==0,(result.stdout,result.stderr)
    assert json.loads(result.stdout)==report.model_dump(mode="json")


@pytest.mark.asyncio
async def test_model_call_inventory_reader_keeps_legacy_bytes_and_requires_explicit_new_capture(tmp_path):
    from pydantic import ValidationError
    _,original=await manifest_files(tmp_path)
    legacy=original.database_inventory.model_dump(mode="json")
    assert "model_call_activity_captured" not in legacy and "model_call_references" not in legacy
    assert FrameworkDatabaseBackupInventory.model_validate(legacy).model_dump(mode="json")==legacy
    for version in (3,4):
        with pytest.raises(ValidationError,match="model-call activity"):
            FrameworkDatabaseBackupInventory.model_validate({**legacy,"schema_version":version})
    current={**legacy,"schema_version":3,"model_call_activity_captured":False,"model_call_references":[]}
    assert FrameworkDatabaseBackupInventory.model_validate(current).model_dump(mode="json")==current
    with pytest.raises(ValidationError,match="Older inventory"):
        FrameworkDatabaseBackupInventory.model_validate({**current,"schema_version":1})


@pytest.mark.asyncio
async def test_uncaptured_model_table_is_incomplete_in_current_audit_but_legacy_wire_is_unchanged(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest,write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention

    path,original=await manifest_files(tmp_path)
    legacy=audit_backup_retention(path).model_dump(mode="json")
    assert legacy["schema_version"]==1 and "model_call_activity_captured" not in legacy
    facts=original.database_inventory.model_copy(update={"schema_version":3,
        "model_call_activity_captured":False,"model_call_references":()})
    output=tmp_path/"uncaptured-model-inventory.json"
    digest=write_database_backup_inventory(output,facts)
    manifest=FrameworkBackupManifest.model_validate({**original.model_dump(mode="json"),
        "database_inventory":facts.model_dump(mode="json"),"database_inventory_file":output.name,
        "database_inventory_sha256":digest})
    current=tmp_path/"uncaptured-model-manifest.json"
    write_backup_manifest(current,manifest)
    report=audit_backup_retention(current)
    assert report.schema_version==2 and report.status=="incomplete"
    assert report.model_call_activity_captured is False and report.model_call_reference_count==0
    assert report.preservation_model_calls==() and report.issues==("model_call_activity_unavailable",)
    assert audit_backup_retention(path).model_dump(mode="json")==legacy


@pytest.mark.asyncio
async def test_retention_audit_exposes_unrelated_unresolved_delta_parent(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention

    path, original = await manifest_files(tmp_path)
    facts = original.database_inventory
    orphan = FrameworkCheckpointInventory(
        thread_id="orphan-thread", checkpoint_namespace="historical", binding_id=None,
        checkpoint_parents={"orphan-checkpoint": "missing-parent"}, blobs=(), writes=(),
    )
    updated_facts = facts.model_copy(update={"checkpoint_scopes": (*facts.checkpoint_scopes, orphan)})
    inventory_path = tmp_path / "retention-inventory.json"
    inventory_sha = write_database_backup_inventory(inventory_path, updated_facts)
    payload = original.model_dump(mode="json")
    payload["database_inventory"] = updated_facts.model_dump(mode="json")
    payload["database_inventory_file"] = inventory_path.name
    payload["database_inventory_sha256"] = inventory_sha
    updated = FrameworkBackupManifest.model_validate(payload)
    manifest_path = tmp_path / "retention-manifest.json"
    write_backup_manifest(manifest_path, updated)

    report = audit_backup_retention(manifest_path)

    assert report.status == "incomplete"
    assert report.unresolved_parent_ids == ("missing-parent",)
    assert report.issues == ("checkpoint_ancestor_unresolved",)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "result_status", "expected_preservation"), [
    ("running", None, ("pending-task",)),
    ("paused", "paused", ("pending-task",)),
    ("cancelled", None, ()),
])
async def test_retention_audit_reports_pending_task_that_requires_preservation(
    tmp_path, status, result_status, expected_preservation,
):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention
    from src.runtime.framework_database_backup_inventory import FrameworkTaskRetentionReference

    path, original = await manifest_files(tmp_path)
    facts = original.database_inventory.model_copy(update={
        "task_references": (FrameworkTaskRetentionReference(
            task_id="pending-task", operation="approval_resume", status=status,
            result_status=result_status, session_id="session", binding_id="binding", parent_task_id=None,
            reference_id="approval", updated_at=datetime.now(timezone.utc),
        ),),
    })
    inventory_path = tmp_path / "pending-inventory.json"
    inventory_sha = write_database_backup_inventory(inventory_path, facts)
    payload = original.model_dump(mode="json")
    payload["database_inventory"] = facts.model_dump(mode="json")
    payload["database_inventory_file"] = inventory_path.name
    payload["database_inventory_sha256"] = inventory_sha
    updated = FrameworkBackupManifest.model_validate(payload)
    manifest_path = tmp_path / "pending-task-manifest.json"
    write_backup_manifest(manifest_path, updated)

    report = audit_backup_retention(manifest_path)

    assert report.task_reference_count == 1
    assert report.preservation_task_ids == expected_preservation
    assert report.task_activity_captured is True


@pytest.mark.asyncio
async def test_retention_audit_cli_reports_without_mutating_manifest(tmp_path):
    path, _ = await manifest_files(tmp_path)
    original = path.read_bytes()
    result = subprocess.run([
        sys.executable, "-m", "src.cli.framework_backup_retention_audit", "--manifest", str(path),
    ], cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout)["status"] == "complete"
    assert path.read_bytes() == original


def test_task_retention_reference_excludes_private_execution_material():
    from src.runtime.framework_database_backup_inventory import FrameworkTaskRetentionReference

    reference = FrameworkTaskRetentionReference(
        task_id="task-1", operation="approval_resume", status="waiting_resource",
        result_status=None, session_id="session", binding_id="binding", parent_task_id=None,
        reference_id="approval-1", updated_at=datetime.now(timezone.utc),
    )
    payload = reference.model_dump_json()
    assert "input_payload" not in payload and "result_payload" not in payload
    assert "lease_token" not in payload and "owner_token" not in payload


def test_task_activity_capture_flag_requires_the_task_table():
    from src.runtime.framework_database_backup_inventory import _task_activity_captured

    assert _task_activity_captured({"agent_task": True}) is True
    assert _task_activity_captured({"agent_task": False}) is False


def test_memory_activity_capture_requires_source_and_all_derived_tables():
    from src.runtime.framework_database_backup_inventory import _memory_activity_captured

    assert _memory_activity_captured({
        "memory": True,
        "memory_embedding_operations": True,
        "memory_vector_replicas": True,
        "memory_vector_queries": True,
        "memory_vector_repairs": True,
    }) is True
    assert _memory_activity_captured({
        "memory": False,
        "memory_embedding_operations": True,
        "memory_vector_replicas": True,
        "memory_vector_queries": True,
        "memory_vector_repairs": True,
    }) is False


def test_approval_retention_reference_contains_no_decision_payload():
    from src.runtime.framework_database_backup_inventory import FrameworkApprovalRetentionReference

    reference = FrameworkApprovalRetentionReference(
        approval_id="approval-1", session_id="session", binding_id="binding",
        status="pending", journal_state="queued", created_at=datetime.now(timezone.utc),
        resolved_at=None,
    )
    payload = reference.model_dump_json()
    assert "reason" not in payload and "metadata" not in payload
    assert "decision" not in payload and "proof" not in payload


@pytest.mark.asyncio
async def test_retention_audit_reports_pending_approval_that_requires_preservation(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention
    from src.runtime.framework_database_backup_inventory import FrameworkApprovalRetentionReference

    path, original = await manifest_files(tmp_path)
    facts = original.database_inventory.model_copy(update={
        "approval_references": (FrameworkApprovalRetentionReference(
            approval_id="pending-approval", session_id="session", binding_id="binding",
            status="pending", journal_state="queued", created_at=datetime.now(timezone.utc),
            resolved_at=None,
        ),),
    })
    inventory_path = tmp_path / "approval-inventory.json"
    approval_sha = write_database_backup_inventory(inventory_path, facts)
    payload = original.model_dump(mode="json")
    payload.update(database_inventory=facts.model_dump(mode="json"),
        database_inventory_file=inventory_path.name, database_inventory_sha256=approval_sha)
    updated = FrameworkBackupManifest.model_validate(payload)
    manifest_path = tmp_path / "approval-retention-manifest.json"
    write_backup_manifest(manifest_path, updated)

    report = audit_backup_retention(manifest_path)

    assert report.approval_reference_count == 1
    assert report.preservation_approval_ids == ("pending-approval",)
    assert report.approval_activity_captured is True


@pytest.mark.asyncio
@pytest.mark.parametrize("captured,applied,binding", [
    (True, False, "binding"), (True, True, "binding"), (False, False, "binding"), (False, False, None)])
async def test_retention_keeps_delivered_approval_until_application_was_observed(tmp_path, captured, applied, binding):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention
    from src.runtime.framework_database_backup_inventory import FrameworkApprovalRetentionReference

    _, original = await manifest_files(tmp_path)
    now = datetime.now(timezone.utc)
    approval = FrameworkApprovalRetentionReference(approval_id="original-approval", session_id="session",
        binding_id=binding, status="approved", journal_state="delivered", created_at=now,
        journal_application_captured=captured, journal_applied_at=now if applied else None)
    facts = FrameworkDatabaseBackupInventory.model_validate({
        **original.database_inventory.model_dump(mode="json"), "schema_version":5,
        "model_call_activity_captured":False, "model_call_references":[],
        "approval_application_captured":captured, "approval_references":[approval.model_dump(mode="json")]})
    output = tmp_path / "application-inventory.json"
    digest = write_database_backup_inventory(output, facts)
    manifest = FrameworkBackupManifest.model_validate({**original.model_dump(mode="json"),
        "database_inventory":facts.model_dump(mode="json"), "database_inventory_file":output.name,
        "database_inventory_sha256":digest})
    path = tmp_path / "application-manifest.json"
    write_backup_manifest(path, manifest)
    before = path.read_bytes(), output.read_bytes()
    report = audit_backup_retention(path)
    assert report.schema_version == 3 and report.approval_application_captured is captured
    assert report.preservation_approval_ids == (() if applied else ("original-approval",))
    assert ("approval_application_unavailable" in report.issues) is (not captured)
    assert (path.read_bytes(), output.read_bytes()) == before
    result = subprocess.run([sys.executable, "-m", "src.cli.framework_backup_retention_audit",
        "--manifest", str(path)], capture_output=True, cwd=Path(__file__).resolve().parents[1], timeout=60)
    assert result.returncode == 0, (result.stdout, result.stderr)
    assert json.loads(result.stdout) == report.model_dump(mode="json")


@pytest.mark.asyncio
async def test_application_inventory_versions_keep_old_wire_and_require_explicit_observation(tmp_path):
    from pydantic import ValidationError
    from src.runtime.framework_database_backup_inventory import FrameworkApprovalRetentionReference

    _, original = await manifest_files(tmp_path)
    legacy = original.database_inventory.model_dump(mode="json")
    legacy["approval_references"] = [FrameworkApprovalRetentionReference(approval_id="old-approval",
        session_id="session", binding_id="binding", status="approved", journal_state="delivered",
        created_at=datetime.now(timezone.utc)).model_dump(mode="json")]
    for version in (1,2,3,4):
        payload = {**legacy, "schema_version":version}
        if version >= 3:
            payload.update(model_call_activity_captured=False, model_call_references=[])
        if version in (2,4):
            payload["postgres_snapshot_id"] = "original-exported-snapshot"
        assert FrameworkDatabaseBackupInventory.model_validate(payload).model_dump(mode="json") == payload
        with pytest.raises(ValidationError, match="Older inventory"):
            FrameworkDatabaseBackupInventory.model_validate({**payload, "approval_application_captured":False})
    current = {**legacy, "schema_version":5, "model_call_activity_captured":False,
        "model_call_references":[], "approval_application_captured":True}
    with pytest.raises(ValidationError, match="approval.*application"):
        FrameworkDatabaseBackupInventory.model_validate(current)
    current["approval_references"][0]["journal_application_captured"] = True
    assert FrameworkDatabaseBackupInventory.model_validate(current).model_dump(mode="json") == current
    with pytest.raises(ValidationError, match="exported snapshot"):
        FrameworkDatabaseBackupInventory.model_validate({**current, "schema_version":6})
    with pytest.raises(ValidationError, match="no exported snapshot"):
        FrameworkDatabaseBackupInventory.model_validate({**current, "postgres_snapshot_id":"not-exported"})


@pytest.mark.asyncio
async def test_retention_preserves_bound_docker_intent_without_exact_cleanup(tmp_path):
    from src.runtime.framework_backup_retention_audit import summarize_backup_retention
    from src.runtime.framework_database_backup_inventory import (
        FrameworkResourceAllocationRetentionReference, FrameworkResourceCleanupRetentionReference,
    )

    # §1282 / §1295 had nine bound allocations without any matching receipt.
    _, manifest = await manifest_files(tmp_path)
    now = datetime.now(timezone.utc)
    missing = [f"missing-{n}" for n in range(9)]
    cases = ["intact", "wrong-target", "skipped", "drifted", "old-no-target", "no-bound-at", "conflicting", "other-slot"]
    intents = tuple(FrameworkResourceAllocationRetentionReference(allocation_id=name,
        resource_type="docker", resource_id="slot", state="bound", created_at=now,
        bound_at=None if name == "no-bound-at" else now,
        external_resource_id=None if name == "old-no-target" else "a" * 64) for name in missing + cases)
    receipts = tuple(FrameworkResourceCleanupRetentionReference(task_id=name, allocation_id=name,
        resource_id="another" if name == "other-slot" else "slot", resource_type="docker",
        external_resource_id="b" * 64 if name == "wrong-target" else "a" * 64,
        status="skipped" if name == "skipped" else "completed", attempts=1, updated_at=now, completed_at=now,
        reconciliation_status="drifted" if name == "drifted" else "completed") for name in cases)
    failed = receipts[-2].model_copy(update={"task_id": "unresolved", "status": "failed",
        "reconciliation_status": "unknown", "completed_at": None})
    inventory = manifest.database_inventory.model_copy(update={"resource_allocation_activity_captured": True,
        "resource_allocation_references": intents, "resource_cleanup_activity_captured": True,
        "resource_cleanup_references": (*receipts, failed)})
    report = summarize_backup_retention(manifest.model_copy(update={"database_inventory": inventory}), "a" * 64)
    assert report.preservation_allocation_ids == tuple(sorted(missing + cases[1:]))
    assert report.preservation_cleanup_task_ids == ("drifted", "unresolved")


@pytest.mark.asyncio
async def test_retention_audit_preserves_uncertain_resource_and_runner_effects(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention
    from src.runtime.framework_database_backup_inventory import (
        FrameworkResourceAllocationRetentionReference,
        FrameworkResourceCleanupRetentionReference,
        FrameworkResourceCleanupQueryRetentionReference,
        FrameworkRunnerReconciliationReference,
        FrameworkMemoryRetentionReference,
    )

    path, original = await manifest_files(tmp_path)
    now = datetime.now(timezone.utc)
    facts = original.database_inventory.model_copy(update={
        "resource_cleanup_activity_captured": True,
        "resource_cleanup_references": (
            FrameworkResourceCleanupRetentionReference(task_id="cleanup-unknown", resource_id="resource",
                resource_type="docker", allocation_id="allocation", status="failed",
                reconciliation_status="unknown", attempts=1, updated_at=now),
            FrameworkResourceCleanupRetentionReference(task_id="cleanup-drifted", resource_id="resource",
                resource_type="docker", allocation_id="allocation", status="invalid",
                reconciliation_status="drifted", attempts=1, updated_at=now),
        ),
        "resource_cleanup_query_activity_captured": True,
        "resource_cleanup_query_references": (FrameworkResourceCleanupQueryRetentionReference(
            query_id="query-unknown", task_id="cleanup-unknown", status="pending",
            requested_at=now, recorded_at=None),),
        "resource_allocation_activity_captured": True,
        "resource_allocation_references": (FrameworkResourceAllocationRetentionReference(
            allocation_id="allocation", resource_id="resource", resource_type="docker", state="unbound",
            created_at=now, bound_at=None),),
        "runner_reconciliation_captured": True,
        "runner_reconciliation_references": (
            FrameworkRunnerReconciliationReference(source_kind="runner_journal", source_path="journal",
                runner_id="runner", task_id="runner-unknown", assignment_id="assignment",
                journal_phase="executing", status="unknown", reason_code="journal_unacknowledged"),
            FrameworkRunnerReconciliationReference(source_kind="runner_journal", source_path="journal",
                runner_id="runner", task_id="runner-drifted", assignment_id="assignment-2",
                journal_phase="conflict", status="drifted", reason_code="journal_conflict"),
        ),
        "memory_activity_captured": True,
        "memory_references": (
            FrameworkMemoryRetentionReference(source_kind="vector_repair", operation_id="memory-op",
                entry_id="repair-1", memory_id="memory-1", status="unknown",
                requested_at=now, recorded_at=None),
        ),
    })
    inventory_path = tmp_path / "resource-retention-inventory.json"
    inventory_sha = write_database_backup_inventory(inventory_path, facts)
    payload = original.model_dump(mode="json")
    payload.update(database_inventory=facts.model_dump(mode="json"),
        database_inventory_file=inventory_path.name, database_inventory_sha256=inventory_sha)
    manifest = FrameworkBackupManifest.model_validate(payload)
    manifest_path = tmp_path / "resource-retention-manifest.json"
    write_backup_manifest(manifest_path, manifest)

    report = audit_backup_retention(manifest_path)

    assert report.preservation_cleanup_task_ids == ("cleanup-drifted", "cleanup-unknown")
    assert report.preservation_cleanup_query_ids == ("query-unknown",)
    assert report.preservation_allocation_ids == ("allocation",)
    assert report.preservation_runner_task_ids == ("runner-drifted", "runner-unknown")
    assert report.preservation_memory_operation_ids == ("memory-op",)
    assert report.resource_cleanup_reference_count == 2
    assert report.resource_cleanup_query_reference_count == 1
    assert report.resource_allocation_reference_count == 1
    assert report.runner_reconciliation_reference_count == 2
    assert report.memory_reference_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("archive_kind", ["missing", "same_name_other_task", "original"])
@pytest.mark.parametrize("source_kind", ["runner_journal", "server_state"])
async def test_retention_audit_requires_original_unfinished_runner_records(tmp_path, monkeypatch, archive_kind, source_kind):
    from src.application.compatibility.runner_journal import RunnerJournal
    from src.runtime import framework_backup_restore as restore
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention
    from src.runtime.framework_database_backup_inventory import capture_runner_reconciliation_references
    from src.runtime.framework_runner_backup import backup_runner_files

    _, base = await manifest_files(tmp_path)
    name = "runner # 未决.sqlite3" if source_kind == "runner_journal" else "runner-state.json"
    original = tmp_path / "original" / name
    other = tmp_path / "replacement" / name
    for path, task in ((original, "original-task"), (other, "different-task")):
        row = {"task_id": task, "assigned_runner_id": "fixture-runner",
            "metadata": {"assignment_id": "original-assignment"}}
        if source_kind == "runner_journal":
            journal = RunnerJournal(path, base_url="http://runner", runner_id="fixture-runner")
            try:
                journal.enqueue([row])
                journal.update("original-assignment", "executing")
            finally:
                journal.close()
        else:
            path.parent.mkdir()
            path.write_text(json.dumps({"schema_version": 1, "tasks": [{**row, "status": "recovery_required"}]}),
                encoding="utf-8")
    if source_kind == "runner_journal":
        references = capture_runner_reconciliation_references(journal_paths=(original,))
    else:
        references = capture_runner_reconciliation_references(state_paths=(original,))
    assert len(references) == 1 and references[0].task_id == "original-task" and references[0].status == "unknown"
    facts = base.database_inventory.model_copy(update={
        "runner_reconciliation_captured": True, "runner_reconciliation_references": references,
    })
    inventory = tmp_path / "runner-inventory.json"
    digest = write_database_backup_inventory(inventory, facts)
    payload = base.model_dump(mode="json")
    payload.update(database_inventory=facts.model_dump(mode="json"),
        database_inventory_file=inventory.name, database_inventory_sha256=digest)
    if archive_kind != "missing":
        source = original if archive_kind == "original" else other
        archive_path = tmp_path / "runner-recovery.zip"
        archive = await backup_runner_files(((source_kind, source),), archive_path)
        payload.update(runner_archive=archive.model_dump(mode="json"), runner_archive_file=archive_path.name)
    path = tmp_path / "runner-recovery-manifest.json"
    write_backup_manifest(path, FrameworkBackupManifest.model_validate(payload))
    before = {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.rglob("*") if p.is_file()}
    if archive_kind == "same_name_other_task":
        with pytest.raises(ValueError, match="Runner archive reconciliation differs"):
            audit_backup_retention(path)
    else:
        report = audit_backup_retention(path)
        assert report.preservation_runner_task_ids == ("original-task",)
        if archive_kind == "missing":
            assert report.status == "incomplete"
            assert report.issues == ("runner_recovery_files_unavailable",)
        else:
            assert report.status == "complete" and report.issues == ()
    if archive_kind != "original":
        monkeypatch.setattr(restore, "validate_postgres_restore_target",
            lambda *args, **kwargs: pytest.fail("retention gate must run before target access"))
        reason = "runner_recovery_files_unavailable" if archive_kind == "missing" else "Runner archive reconciliation differs"
        with pytest.raises(ValueError, match=reason):
            await restore.restore_backup_manifest(object(), path, redis_client=object(), mysql_client_options="unused",
                require_retention_complete=True)
    assert {p: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.rglob("*") if p.is_file()} == before


@pytest.mark.asyncio
async def test_retention_audit_marks_legacy_inventory_without_task_activity_capture(tmp_path):
    from src.runtime.framework_backup_retention_audit import audit_backup_retention

    # A v2 inventory written before task retention facts were introduced must
    # stay explicitly incomplete instead of being treated as an empty task set.
    path, _ = await manifest_files(tmp_path, task_activity_captured=False)
    report = audit_backup_retention(path)
    assert report.status == "incomplete"
    assert report.task_activity_captured is False
    assert report.issues == ("task_activity_unavailable",)


@pytest.mark.asyncio
async def test_retention_audit_rejects_current_inventory_with_missing_memory_tables(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention
    from src.runtime.framework_database_backup_inventory import write_database_backup_inventory

    path, original = await manifest_files(tmp_path)
    facts = original.database_inventory.model_copy(update={
        "table_presence": {
            "memory": True,
            "memory_embedding_operations": False,
            "memory_vector_replicas": False,
            "memory_vector_queries": False,
            "memory_vector_repairs": False,
        },
        "memory_activity_captured": False,
    })
    inventory_path = tmp_path / "memory-missing-inventory.json"
    inventory_sha = write_database_backup_inventory(inventory_path, facts)
    payload = original.model_dump(mode="json")
    payload.update(database_inventory=facts.model_dump(mode="json"),
        database_inventory_file=inventory_path.name, database_inventory_sha256=inventory_sha)
    manifest_path = tmp_path / "memory-missing-manifest.json"
    write_backup_manifest(manifest_path, FrameworkBackupManifest.model_validate(payload))

    report = audit_backup_retention(manifest_path)

    assert report.status == "incomplete"
    assert "memory_activity_unavailable" in report.issues


@pytest.mark.asyncio
async def test_v2_manifest_requires_local_archive_for_present_inventory_files(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest
    from src.runtime.framework_database_backup_inventory import FrameworkLocalFileReference

    path, manifest = await manifest_files(tmp_path)
    local_path = tmp_path / "observed-artifact.txt"
    local_path.write_bytes(b"present local artifact")
    local_content = local_path.read_bytes()
    facts = manifest.database_inventory.model_copy(update={
        "local_file_references": (FrameworkLocalFileReference(
            artifact_id="artifact", path=str(local_path), status="present",
            sha256=hashlib.sha256(local_content).hexdigest(), size_bytes=len(local_content),
        ),),
    })
    payload = manifest.model_dump(mode="json")
    payload["database_inventory"] = facts.model_dump(mode="json")
    payload["database_inventory_sha256"] = hashlib.sha256(facts.model_dump_json(indent=2).encode()).hexdigest()
    with pytest.raises(ValueError, match="local file archive"):
        FrameworkBackupManifest.model_validate(payload)


@pytest.mark.asyncio
async def test_v2_manifest_binds_runner_local_artifact_archive_to_inventory(tmp_path):
    from src.runtime.framework_database_backup_inventory import FrameworkRunnerArtifactReference
    from src.runtime.framework_runner_backup import backup_runner_files
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    _, manifest = await manifest_files(tmp_path)
    state = tmp_path / "runner_state.json"
    source = tmp_path / "runner-evidence.log"
    content = b"runner evidence"
    source.write_bytes(content)
    state.write_text("{}", encoding="utf-8")
    runner = FrameworkRunnerArtifactReference(source_kind="server_state", source_path=str(state),
        runner_id="runner", task_id="task", artifact_id="runner-local", uri=str(source),
        local_path=str(source), status="present", sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content))
    facts = manifest.database_inventory.model_copy(update={"runner_artifact_references": (runner,)})
    runner_archive = await backup_runner_files((("server_state", state),), tmp_path / "runner.zip",
        artifact_references=(runner,))
    payload = manifest.model_dump(mode="json")
    payload.update(database_inventory=facts.model_dump(mode="json"),
        database_inventory_sha256=hashlib.sha256(facts.model_dump_json(indent=2).encode()).hexdigest(),
        runner_archive=runner_archive.model_dump(mode="json"), runner_archive_file="runner.zip")
    assert FrameworkBackupManifest.model_validate(payload).runner_archive == runner_archive


@pytest.mark.asyncio
async def test_v2_manifest_restores_runner_artifact_to_explicit_cross_host_target(tmp_path, monkeypatch):
    from src.runtime import framework_backup_restore as restore
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_database_backup_inventory import FrameworkRunnerArtifactReference
    from src.runtime.framework_runner_backup import backup_runner_files

    original_path, original = await manifest_files(tmp_path)
    state = tmp_path / "runner_state.json"
    source = tmp_path / "runner-evidence.log"
    content = b"manifest cross-host runner evidence"
    source.write_bytes(content)
    state.write_text("{}", encoding="utf-8")
    runner = FrameworkRunnerArtifactReference(source_kind="server_state", source_path=str(state),
        runner_id="runner", task_id="task", artifact_id="runner-manifest-map", uri=str(source),
        local_path=str(source), status="present", sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=len(content))
    facts = original.database_inventory.model_copy(update={"runner_artifact_references": (runner,)})
    inventory_path = tmp_path / "runner-inventory.json"
    inventory_sha = write_database_backup_inventory(inventory_path, facts)
    runner_archive = await backup_runner_files((("server_state", state),), tmp_path / "runner.zip",
        artifact_references=(runner,))
    manifest = FrameworkBackupManifest.model_validate({**original.model_dump(),
        "database_inventory": facts.model_dump(mode="json"), "database_inventory_file": inventory_path.name,
        "database_inventory_sha256": inventory_sha, "runner_archive": runner_archive.model_dump(mode="json"),
        "runner_archive_file": "runner.zip"})
    manifest_path = tmp_path / "runner-map-manifest.json"
    write_backup_manifest(manifest_path, manifest)
    target_root = tmp_path / "target-host"
    target_root.mkdir()
    target = target_root / "runner-data" / source.name
    for name in ("validate_postgres_restore_target", "validate_mysql_restore_target",
        "restore_postgres_database", "restore_mysql_tables"):
        monkeypatch.setattr(restore, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "validate_redis_restore_target", AsyncMock(return_value=None))
    monkeypatch.setattr(restore, "restore_redis_keys", AsyncMock(return_value={}))
    monkeypatch.setattr(restore, "validate_framework_object_restore_target", AsyncMock(return_value=None))
    monkeypatch.setattr(restore, "restore_framework_objects", AsyncMock(return_value={}))
    source.unlink()
    result = await restore.restore_backup_manifest(object(), manifest_path, redis_client=object(),
        mysql_client_options="private.cnf", object_storage=object(), runner_destination_root=target_root,
        runner_artifact_destinations={runner.artifact_id: target})
    assert result["stages"]["runner"] == {"created": 2, "existing": 0}
    assert target.read_bytes() == content
    assert (target_root / "server_state" / state.name).read_text(encoding="utf-8") == "{}"


@pytest.mark.asyncio
async def test_v2_restore_keeps_original_local_artifact_download_path(tmp_path, monkeypatch):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient
    from src.api.routes.sessions import router
    from src.runtime import framework_backup_restore as restore
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_consistent_backup import FrameworkBackupArtifactReference
    from src.runtime.framework_database_backup_inventory import FrameworkLocalFileReference
    from src.runtime.framework_local_file_backup import backup_local_files
    from src.schemas.tool_job import ToolArtifactRecord

    _, original = await manifest_files(tmp_path)
    artifact_root = tmp_path / 'artifacts'
    path = artifact_root / 'session' / 'turn' / 'evidence.bin'
    path.parent.mkdir(parents=True)
    content = b'\x00original-local-evidence\xff'
    path.write_bytes(content)
    local = FrameworkLocalFileReference(artifact_id='local-artifact', path=str(path), status='present',
        sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))
    archived = await backup_local_files((local,), tmp_path / 'local.zip')
    facts = original.database_inventory.model_copy(update={
        'local_file_references': (local,),
        'tool_artifact_references': (FrameworkBackupArtifactReference(artifact_id=local.artifact_id,
            path=local.path, storage_mode='path_only'),),
    })
    inventory_sha = write_database_backup_inventory(tmp_path / 'local-inventory.json', facts)
    manifest = FrameworkBackupManifest.model_validate({**original.model_dump(),
        'database_inventory': facts, 'database_inventory_file': 'local-inventory.json',
        'database_inventory_sha256': inventory_sha, 'local_file_archive': archived,
        'local_file_archive_file': 'local.zip'})
    manifest_path = tmp_path / 'local-manifest.json'
    write_backup_manifest(manifest_path, manifest)
    artifact = ToolArtifactRecord(id=local.artifact_id, tool_job_id='job', session_id='session', turn_id='turn',
        trace_id='trace', tool_key='test', artifact_type='file', path=local.path, created_at=datetime.now(timezone.utc))
    app = FastAPI()
    app.include_router(router, prefix='/api/v1')
    app.state.session_service = SimpleNamespace(get_session=AsyncMock(return_value=object()))
    app.state.tool_job_service = SimpleNamespace(get_artifact=AsyncMock(return_value=artifact))
    app.state.settings = SimpleNamespace(storage=SimpleNamespace(artifact_root_dir=str(artifact_root)))
    for name in ('validate_postgres_restore_target', 'validate_mysql_restore_target',
        'restore_postgres_database', 'restore_mysql_tables'):
        monkeypatch.setattr(restore, name, lambda *args, **kwargs: None)
    for name in ('validate_redis_restore_target', 'validate_framework_object_restore_target',
        'restore_redis_keys', 'restore_framework_objects'):
        monkeypatch.setattr(restore, name, AsyncMock(return_value={}))
    path.unlink()  # Remove only this test's source to expose reliance on the old path.
    async with AsyncClient(transport=ASGITransport(app=app), base_url='http://test') as client:
        url = f'/api/v1/sessions/session/artifacts/{artifact.id}/content'
        assert (await client.get(url)).status_code == 404
        result = await restore.restore_backup_manifest(object(), manifest_path, redis_client=object(),
            object_storage=object(), mysql_client_options='private.cnf', local_file_destination_root=artifact_root)
        assert result['stages']['local_files'] == {'created': 1, 'existing': 0}
        response = await client.get(url)
        assert response.status_code == 200, 'Restored bytes must be reachable through the persisted artifact path'
        assert response.content == content
    assert artifact.path == local.path and path.read_bytes() == content


@pytest.mark.asyncio
async def test_v2_manifest_restores_local_artifact_to_explicit_cross_host_target(tmp_path, monkeypatch):
    from src.runtime import framework_backup_restore as restore
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_consistent_backup import FrameworkBackupArtifactReference
    from src.runtime.framework_database_backup_inventory import FrameworkLocalFileReference
    from src.runtime.framework_local_file_backup import backup_local_files

    _, original = await manifest_files(tmp_path)
    source = tmp_path / "source-host" / "artifacts" / "evidence.bin"
    source.parent.mkdir(parents=True)
    content = b"manifest cross-host local evidence"
    source.write_bytes(content)
    local = FrameworkLocalFileReference(artifact_id="local-cross-host", path=str(source), status="present",
        sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))
    archive = await backup_local_files((local,), tmp_path / "local.zip")
    facts = original.database_inventory.model_copy(update={
        "local_file_references": (local,),
        "tool_artifact_references": (FrameworkBackupArtifactReference(artifact_id=local.artifact_id,
            path=local.path, storage_mode="path_only"),),
    })
    inventory_path = tmp_path / "local-inventory.json"
    inventory_sha = write_database_backup_inventory(inventory_path, facts)
    manifest = FrameworkBackupManifest.model_validate({**original.model_dump(),
        "database_inventory": facts, "database_inventory_file": inventory_path.name,
        "database_inventory_sha256": inventory_sha, "local_file_archive": archive,
        "local_file_archive_file": "local.zip"})
    manifest_path = tmp_path / "local-map-manifest.json"
    write_backup_manifest(manifest_path, manifest)
    target_root = tmp_path / "target-host"
    target_root.mkdir()
    target = target_root / "mapped" / source.name
    for name in ("validate_postgres_restore_target", "validate_mysql_restore_target",
        "restore_postgres_database", "restore_mysql_tables"):
        monkeypatch.setattr(restore, name, lambda *args, **kwargs: None)
    monkeypatch.setattr(restore, "validate_redis_restore_target", AsyncMock(return_value=None))
    monkeypatch.setattr(restore, "restore_redis_keys", AsyncMock(return_value={}))
    monkeypatch.setattr(restore, "validate_framework_object_restore_target", AsyncMock(return_value=None))
    monkeypatch.setattr(restore, "restore_framework_objects", AsyncMock(return_value={}))
    source.unlink()
    result = await restore.restore_backup_manifest(object(), manifest_path, redis_client=object(),
        object_storage=object(), mysql_client_options="private.cnf", local_file_destination_root=target_root,
        local_artifact_destinations={local.artifact_id: target})
    assert result["stages"]["local_files"] == {"created": 1, "existing": 0}
    assert target.read_bytes() == content


@pytest.mark.asyncio
@pytest.mark.parametrize('drift,reason',[
    ('database','source database'),('digest','inventory SHA-256'),('checkpoint','selected checkpoint'),
    ('v1','v1 cannot include database inventory'),('missing','v2 requires database inventory'),
])
async def test_v2_manifest_rejects_incompatible_database_facts(tmp_path,drift,reason):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    _,manifest=await manifest_files(tmp_path)
    payload=manifest.model_dump(mode='json')
    if drift=='database':
        payload['database_inventory']['source_database']='different'
    elif drift=='checkpoint':
        payload['database_inventory']['checkpoint_scopes'][0]['checkpoint_parents']={}
    elif drift=='digest':
        payload['database_inventory_sha256']='0'*64
    elif drift=='v1':
        payload['schema_version']=1
    else:
        for name in ['database_inventory','database_inventory_file','database_inventory_sha256']:
            payload.pop(name)
    if drift in {'database','checkpoint'}:
        facts=FrameworkDatabaseBackupInventory.model_validate(payload['database_inventory'])
        payload['database_inventory_sha256']=hashlib.sha256(facts.model_dump_json(indent=2).encode()).hexdigest()
    with pytest.raises(ValueError,match=reason):
        FrameworkBackupManifest.model_validate(payload)


@pytest.mark.asyncio
async def test_v2_inventory_drift_is_rejected_before_restore_target_access(tmp_path,monkeypatch):
    from src.runtime import framework_backup_restore as restore

    path,_=await manifest_files(tmp_path)
    (tmp_path/'database-inventory.json').write_bytes(b'changed inventory')

    def forbidden(*args,**kwargs):
        pytest.fail('Invalid database inventory reached target I/O')

    monkeypatch.setattr(restore,'validate_postgres_restore_target',forbidden)
    with pytest.raises(ValueError,match='Database inventory file SHA-256'):
        await restore.restore_backup_manifest(object(),path,redis_client=object(),object_storage=object(),
            mysql_client_options='private.cnf')


@pytest.mark.asyncio
@pytest.mark.parametrize('missing',['blobs','writes'])
async def test_v2_inventory_must_include_selected_checkpoint_storage_identities(tmp_path,missing):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure

    _,manifest=await manifest_files(tmp_path)
    payload=manifest.model_dump(mode='json')
    field='checkpoint_blob_keys' if missing=='blobs' else 'checkpoint_write_keys'
    payload['closure'][field]=['payload:1' if missing=='blobs' else 'checkpoint:path:task:0:payload']
    closure=FrameworkBackupClosure.model_validate(payload['closure'])
    payload['closure_sha256']=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest()
    with pytest.raises(ValueError,match='omits selected checkpoint'):
        FrameworkBackupManifest.model_validate(payload)


@pytest.mark.asyncio
async def test_manifest_cli_explicit_inventory_option_writes_v2_and_verifier_reads_it(tmp_path):
    path,manifest=await manifest_files(tmp_path)
    for key in ['postgres','mysql','redis','object_archive']:
        (tmp_path/(key+'-reference.json')).write_text(getattr(manifest,key).model_dump_json())
    output=tmp_path/'cli-manifest.json'
    args=[sys.executable,'-m','src.cli.framework_backup_manifest','--manifest-id','explicit-v2',
        '--postgres-reference',str(tmp_path/'postgres-reference.json'),'--mysql-reference',str(tmp_path/'mysql-reference.json'),
        '--redis-reference',str(tmp_path/'redis-reference.json'),'--object-reference',str(tmp_path/'object_archive-reference.json'),
        '--object-archive-file','objects.zip','--closure',str(tmp_path/'closure.json'),
        '--database-inventory',str(tmp_path/'database-inventory.json'),'--output',str(output)]
    result=subprocess.run(args,cwd=Path(__file__).resolve().parents[1],capture_output=True,timeout=30)
    (tmp_path/'publish.stdout').write_bytes(result.stdout)
    (tmp_path/'publish.stderr').write_bytes(result.stderr)
    assert result.returncode==0,(result.stdout,result.stderr)
    assert json.loads(output.read_bytes())['schema_version']==2
    verified=subprocess.run([sys.executable,'-m','src.cli.framework_backup_manifest_verify','--manifest',str(output)],
        cwd=Path(__file__).resolve().parents[1],capture_output=True,timeout=30)
    assert verified.returncode==0,(verified.stdout,verified.stderr)
    assert json.loads(verified.stdout)['verified'] is True


def test_v1_wire_does_not_gain_database_inventory_fields():
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    refs=_reference_models()
    closure=_closure(external=False)
    old=FrameworkBackupManifest(manifest_id='old',captured_at=datetime.now(timezone.utc),postgres=refs['postgres'],
        mysql=refs['mysql'],redis=refs['redis'],closure=closure,closure_file='closure.json',
        closure_sha256=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest())
    assert old.schema_version==1
    assert 'database_inventory' not in old.model_dump_json()


@pytest.mark.asyncio
async def test_work_inventory_audits_unbound_queue_and_approved_waiting_job_without_rewriting_v5(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, write_backup_manifest
    from src.runtime.framework_backup_retention_audit import audit_backup_retention

    original_path, original = await manifest_files(tmp_path)
    now = datetime.now(timezone.utc).isoformat()
    legacy = original.database_inventory.model_dump(mode="json")
    legacy.update(schema_version=5, model_call_activity_captured=True, model_call_references=[],
        approval_application_captured=True, approval_references=[dict(approval_id="decision",
            session_id="session", status="approved", journal_application_captured=True,
            created_at=now, resolved_at=now)])
    old = FrameworkDatabaseBackupInventory.model_validate(legacy)
    before = old.model_dump_json()
    assert "unbound_task_references" not in before and "tool_job_references" not in before
    # §1062/1064: no binding or pending turn, and a resolved decision with a still waiting job.
    tasks = [dict(task_id=f"old-{n}", operation="message", status="queued", session_id="second-session",
        turn_id=f"turn-{n}", attempt_no=0, updated_at=now, session_status="idle", pending_turn_matches=False)
        for n in range(3)]
    job = dict(tool_job_id="job", session_id="session", turn_id="turn", tool_key="cli-executor",
        status="waiting_approval", attempt=1, updated_at=now, started_at=None, session_status="completed",
        approval_ids=["decision"])
    current = {**old.model_dump(mode="json"), "schema_version": 7,
        "table_presence": dict(agent_task=True, approval=True, tool_job=True, session=True),
        "unbound_task_references": tasks, "tool_job_references": [job,
            {**job, "tool_job_id": "running", "status": "running", "approval_ids": []},
            {**job, "tool_job_id": "done", "status": "completed", "approval_ids": []}]}
    facts = FrameworkDatabaseBackupInventory.model_validate(current)
    target = tmp_path / "work-inventory.json"
    digest = write_database_backup_inventory(target, facts)
    manifest = FrameworkBackupManifest.model_validate({**original.model_dump(mode="json"),
        "database_inventory": facts.model_dump(mode="json"), "database_inventory_file": target.name,
        "database_inventory_sha256": digest})
    path = tmp_path / "work-manifest.json"
    write_backup_manifest(path, manifest)
    report = audit_backup_retention(path)
    assert report.schema_version == 4 and report.status == "complete"
    assert report.task_reference_count == report.unbound_task_reference_count == 3
    assert report.preservation_task_ids == ("old-0", "old-1", "old-2")
    assert report.tool_job_activity_captured and report.tool_job_reference_count == 3
    assert report.preservation_tool_job_ids == ("job", "running")
    assert report.preservation_approval_ids == ("decision",)
    assert FrameworkDatabaseBackupInventory.model_validate_json(before).model_dump_json() == before
    assert "preservation_tool_job_ids" not in audit_backup_retention(original_path).model_dump_json()

    for invalid in (dict(schema_version=5), dict(tool_job_references=None), dict(unbound_task_references=None),
            dict(postgres_snapshot_id="unexpected"), dict(schema_version=8),
            dict(unbound_task_references=[tasks[0], tasks[0]]), dict(tool_job_references=[job, job]),
            dict(tool_job_references=[{**job, "session_id": "second-session"}]),
            dict(tool_job_references=[{**job, "approval_ids": ["missing"]}]),
            dict(tool_job_references=[{**job, "approval_ids": ["decision", "decision"]}]),
            dict(table_presence={**current["table_presence"], "tool_job": False})):
        with pytest.raises(ValueError):
            FrameworkDatabaseBackupInventory.model_validate({**current, **invalid})


@pytest.mark.asyncio
async def test_work_inventory_keeps_conflicting_decisions_and_unrecognized_queue_state(tmp_path):
    from src.runtime.framework_backup_retention_audit import summarize_backup_retention

    _, manifest = await manifest_files(tmp_path)
    now = datetime.now(timezone.utc)
    job = dict(tool_job_id="conflict", session_id="session", turn_id="turn", tool_key="cli-executor",
        status="denied", attempt=1, updated_at=now, started_at=None, session_status="completed",
        approval_ids=["approved"])
    facts = FrameworkDatabaseBackupInventory.model_validate({**manifest.database_inventory.model_dump(),
        "schema_version": 7, "model_call_activity_captured": True, "model_call_references": (),
        "approval_application_captured": True, "approval_references": [dict(approval_id="approved",
            session_id="session", status="approved", journal_application_captured=True, created_at=now,
            resolved_at=now)], "tool_job_references": [job],
        "unbound_task_references": [dict(task_id="other", operation="message", status="other",
            turn_id="old", session_id="session", attempt_no=0, updated_at=now, session_status="idle",
            pending_turn_matches=False)],
        "table_presence": dict(agent_task=True, approval=True, session=True, tool_job=True)})
    report = summarize_backup_retention(manifest.model_copy(update={"database_inventory": facts}), "a" * 64)
    assert (report.preservation_task_ids, report.preservation_tool_job_ids,
        report.preservation_approval_ids) == (("other",), ("conflict",), ("approved",))


@pytest.mark.asyncio
async def test_work_inventory_reports_unobserved_job_table_instead_of_empty_queue(tmp_path):
    from src.runtime.framework_backup_retention_audit import summarize_backup_retention

    _, manifest = await manifest_files(tmp_path)
    facts = FrameworkDatabaseBackupInventory.model_validate({**manifest.database_inventory.model_dump(),
        "schema_version": 7, "model_call_activity_captured": True, "model_call_references": (),
        "approval_application_captured": True, "unbound_task_references": (), "tool_job_references": (),
        "table_presence": dict(agent_task=True, approval=True, session=True, tool_job=False)})
    report = summarize_backup_retention(manifest.model_copy(update={"database_inventory": facts}), "a" * 64)
    assert report.status == "incomplete" and report.issues == ("tool_job_activity_unavailable",)
    assert report.tool_job_activity_captured is False and report.tool_job_reference_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("version",[2,4,6,8])
async def test_manifest_binds_paired_inventory_exported_snapshot_to_native_archive(tmp_path,version):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest

    _,manifest=await manifest_files(tmp_path)
    payload=manifest.model_dump(mode='json')
    payload['database_inventory'].update(schema_version=version,postgres_snapshot_id=manifest.postgres.snapshot_id)
    if version>=4:
        payload['database_inventory'].update(model_call_activity_captured=True,model_call_references=[])
    if version>=6:
        payload['database_inventory'].update(approval_application_captured=True)
    if version==8:
        payload['database_inventory'].update(unbound_task_references=[], tool_job_references=[],
            table_presence=dict(agent_task=True, approval=True, session=True, tool_job=True))
    facts=FrameworkDatabaseBackupInventory.model_validate(payload['database_inventory'])
    payload['database_inventory_sha256']=hashlib.sha256(facts.model_dump_json(indent=2).encode()).hexdigest()
    assert FrameworkBackupManifest.model_validate(payload).database_inventory.schema_version==version
    payload['postgres']['snapshot_id']='another-exported-snapshot'
    with pytest.raises(ValueError,match='exported snapshot differs'):
        FrameworkBackupManifest.model_validate(payload)


@pytest.mark.asyncio
async def test_manifest_binds_selected_closure_exported_snapshot(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure

    _,manifest=await manifest_files(tmp_path)
    payload=manifest.model_dump(mode='json')
    payload['closure'].update(schema_version=5,postgres_snapshot_id=manifest.postgres.snapshot_id)
    closure=FrameworkBackupClosure.model_validate(payload['closure'])
    payload['closure_sha256']=hashlib.sha256(closure.model_dump_json(indent=2).encode()).hexdigest()
    assert FrameworkBackupManifest.model_validate(payload).closure.schema_version==5
    payload['closure']['postgres_snapshot_id']='another-export'
    changed=FrameworkBackupClosure.model_validate(payload['closure'])
    payload['closure_sha256']=hashlib.sha256(changed.model_dump_json(indent=2).encode()).hexdigest()
    with pytest.raises(ValueError,match='Closure exported snapshot differs'):
        FrameworkBackupManifest.model_validate(payload)


def test_default_closure_wire_keeps_v4_without_snapshot_field():
    closure=_closure(external=False)
    assert closure.schema_version==4 and 'postgres_snapshot_id' not in closure.model_dump_json()


@pytest.mark.parametrize('version,snapshot,reason',[(5,None,'v5 requires'),(4,'export','Older closure')])
def test_closure_snapshot_provenance_rejects_incomplete_or_old_version(version,snapshot,reason):
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure

    value=_closure(external=False).model_dump(mode='json')
    value.update(schema_version=version,postgres_snapshot_id=snapshot)
    with pytest.raises(ValueError,match=reason):
        FrameworkBackupClosure.model_validate(value)


@pytest.mark.asyncio
async def test_manifest_verifies_api_document_asset_bytes_from_database_inventory(tmp_path):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, verify_backup_manifest, write_backup_manifest
    from src.runtime.framework_database_backup_inventory import FrameworkApiDocumentAssetReference, FrameworkGenerationObjectReference
    from src.runtime.framework_object_backup import ObjectBackupItem, backup_framework_objects

    _, original = await manifest_files(tmp_path)
    model = original.database_inventory.model_evidence_objects[0].reference
    api_content = b''
    api_uri = 'rustfs://owned/api-docs/empty'
    generation_content = b'generation-response'
    generation_uri = 'rustfs://owned/generation/response'
    api = FrameworkApiDocumentAssetReference(asset_id='asset-empty', document_id='second-session', version_id=None,
        kind='original', filename='empty.bin', content_type='application/octet-stream', storage_uri=api_uri,
        sha256=hashlib.sha256(api_content).hexdigest(), size_bytes=0, reason='test')
    generation = FrameworkGenerationObjectReference(source_kind='task_response', source_id='generation-task',
        storage_uri=generation_uri, sha256=hashlib.sha256(generation_content).hexdigest(), size_bytes=len(generation_content))
    facts = original.database_inventory.model_copy(update={'api_document_references': (api,),
        'generation_object_references': (generation,)})

    class Storage:
        async def read_object_uri(self, uri):
            content = api_content if uri == api_uri else generation_content if uri == generation_uri else b'second-model'
            return {'content': content, 'content_type': 'application/octet-stream'}

    object_archive = tmp_path / 'api-objects.zip'
    object_reference = await backup_framework_objects(Storage(), [model, ObjectBackupItem(
        storage_uri=api_uri, sha256=api.sha256, size_bytes=api.size_bytes), ObjectBackupItem(
        storage_uri=generation_uri, sha256=generation.sha256, size_bytes=generation.size_bytes)], object_archive)
    inventory_path = tmp_path / 'api-database-inventory.json'
    inventory_bytes = facts.model_dump_json(indent=2).encode()
    inventory_path.write_bytes(inventory_bytes)
    manifest = FrameworkBackupManifest(schema_version=2, manifest_id='api-assets', captured_at=original.captured_at,
        postgres=original.postgres, mysql=original.mysql, redis=original.redis, closure=original.closure,
        closure_file=original.closure_file, closure_sha256=original.closure_sha256, object_archive=object_reference,
        object_archive_file=object_archive.name, database_inventory=facts, database_inventory_file=inventory_path.name,
        database_inventory_sha256=hashlib.sha256(inventory_bytes).hexdigest())
    output = tmp_path / 'api-manifest.json'
    write_backup_manifest(output, manifest)
    assert verify_backup_manifest(output).external_object_uris == tuple(sorted((model.storage_uri, api_uri, generation_uri)))


@pytest.mark.asyncio
@pytest.mark.parametrize('kind,label,field', [
    ('api', 'API document', 'api_document_references'),
    ('operation', 'document operation', 'document_operation_references'),
    ('generation', 'generation', 'generation_object_references'),
])
@pytest.mark.parametrize('corrupt', ['sha256', 'size_bytes'])
async def test_manifest_rejects_each_domain_digest_even_with_valid_inventory_hash(tmp_path, kind, label, field, corrupt):
    from src.runtime.framework_backup_manifest import FrameworkBackupManifest, verify_backup_manifest, write_backup_manifest
    from src.runtime.framework_object_backup import ObjectBackupItem, backup_framework_objects
    from tests.test_framework_object_backup import domain_object_inventory

    _, original = await manifest_files(tmp_path)
    content, uri = b'domain-evidence', 'rustfs://owned/domain/evidence.json'
    reference, = getattr(domain_object_inventory(kind, uri, content), field)
    model = original.database_inventory.model_evidence_objects[0].reference
    class Storage:
        async def read_object_uri(self, target):
            return {'content': content if target == uri else b'second-model', 'content_type': 'application/json'}
    archive = tmp_path / 'domain-objects.zip'
    objects = await backup_framework_objects(Storage(), [model, ObjectBackupItem(storage_uri=uri,
        sha256=reference.sha256, size_bytes=reference.size_bytes)], archive)
    drift = reference.model_copy(update={corrupt: '0' * 64 if corrupt == 'sha256' else reference.size_bytes + 1})
    facts = original.database_inventory.model_copy(update={field: (drift,)})
    inventory_path = tmp_path / 'domain-inventory.json'
    inventory_hash = write_database_backup_inventory(inventory_path, facts)
    manifest = FrameworkBackupManifest.model_validate({**original.model_dump(), 'database_inventory': facts.model_dump(),
        'database_inventory_file': inventory_path.name, 'database_inventory_sha256': inventory_hash,
        'object_archive': objects.model_dump(), 'object_archive_file': archive.name})
    path = tmp_path / 'domain-manifest.json'
    write_backup_manifest(path, manifest)
    before = {value.name: value.read_bytes() for value in tmp_path.iterdir()}
    with pytest.raises(ValueError, match=f'Object archive {label} bytes differ from inventory reference'):
        verify_backup_manifest(path)
    assert {value.name: value.read_bytes() for value in tmp_path.iterdir()} == before
