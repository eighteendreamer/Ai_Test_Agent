"""Database-wide reference facts, without runtime authority or store writes."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from langgraph.checkpoint.base import empty_checkpoint
from psycopg import sql
import pytest
import pytest_asyncio

from src.domain.models import SessionRecord
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.session import SessionStatus
from tests.test_agent_task_dispatch import harness
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness, config, start
from tests.test_framework_consistent_backup import model_reference_harness
from tests.test_framework_object_backup import storage
from tests.test_memory_embedding_backfill_receipts import memory_backfill
from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload


@pytest_asyncio.fixture
async def inventory_harness(model_reference_harness):
    from src.schemas.framework_model_call import FrameworkModelBudget, FrameworkModelCallIntent, FrameworkModelObject

    h = model_reference_harness
    await start(h)
    session = await h.store.get_session(h.session_id)
    foreign_id = str(uuid4())
    await h.store.save_session(SessionRecord(id=foreign_id, title="Inventory second Session",
        status=SessionStatus.idle, session_mode=session.session_mode, runtime_mode=session.runtime_mode,
        mode_key=session.mode_key, created_at=datetime.now(timezone.utc), updated_at=datetime.now(timezone.utc)))
    other = SimpleNamespace(session_id=foreign_id)
    second_binding = make_binding(foreign_id, "turn-" + uuid4().hex)
    task = await h.tasks.submit_v2(make_command(other, second_binding), make_payload(),
        make_message(other, second_binding), idempotency_key=uuid4().hex)
    second = await h.tasks.claim(task.id, worker_id="inventory-second", expected_binding=second_binding)
    await start(h, second)
    queued_binding = make_binding(h.session_id, "turn-" + uuid4().hex)
    await h.tasks.submit_v2(make_command(h, queued_binding),
        make_payload().model_copy(update={"submit_mode": "queued"}), make_message(h, queued_binding),
        idempotency_key=uuid4().hex)
    references = []
    object_prefix = 'codex-database-inventory/' + uuid4().hex
    object_contents = {}
    for owner in (h.owner, second):
        binding = owner.runtime_owner.binding
        await h.calls.freeze(owner.runtime_owner, FrameworkModelBudget(max_calls=8, max_tokens=1000,
            deadline_at=datetime.now(timezone.utc) + timedelta(minutes=5),
            model_config_fingerprints={"primary": binding.model_config_fingerprint}))
        content = binding.binding_id.encode()
        reference = FrameworkModelObject(storage_uri=f"rustfs://{h.settings.storage.rustfs_bucket}/{object_prefix}/{binding.binding_id}/request.json",
            sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))
        intent = FrameworkModelCallIntent(position_version=1, attempt_id="same-attempt-id",
            logical_call_id="inventory-call", branch_id="root", purpose="agent", model_key="primary",
            model_config_fingerprint=binding.model_config_fingerprint, transport="openai_chat_completions",
            request_sha256=reference.sha256, reserved_input_tokens=0, reserved_output_tokens=1)
        await h.calls.prepare_initial(owner.runtime_owner, intent, request=reference)
        references.append(reference)
        object_contents[reference.storage_uri] = content

    checkpoint = empty_checkpoint()
    checkpoint["channel_values"] = {"payload": b"binary-checkpoint-value"}
    checkpoint["channel_versions"] = {"payload": "1"}
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        root = await saver.aput(config(h), checkpoint, {"source": "loop", "step": 0}, {"payload": "1"})
        await saver.aput_writes(root, [("payload", "root-write")], "task-root", "branch:root")
        left = await saver.aput(root, empty_checkpoint(), {"source": "loop", "step": 1}, {})
        right = await saver.aput(root, empty_checkpoint(), {"source": "loop", "step": 1}, {})
        child = await saver.aput(config(h, "task:child"), empty_checkpoint(), {"source": "loop", "step": 0}, {})
        await saver.aput_writes(child, [("payload", "child-write")], "task-child", "branch:child")
    async with h.provider.open(owner=second.runtime_owner) as saver:
        other_config = {"configurable": {"thread_id": second_binding.thread_id, "checkpoint_ns": ""}}
        other_checkpoint = await saver.aput(other_config, empty_checkpoint(), {"source": "loop", "step": 0}, {})
    table = "agent_test_inventory_artifact_" + uuid4().hex[:12]
    h.settings.database.postgres_tool_artifact_table = table
    orphan_thread = "unbound-" + uuid4().hex
    write_only_thread = "write-only-" + uuid4().hex
    artifacts = {h.session_id: "artifact-first", foreign_id: "artifact-second"}
    try:
        # Deliberately create durable path rows directly. This verifies the
        # inventory reader, not ToolJobService production artifact writes.
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE TABLE {} (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, path TEXT NOT NULL, "
                "storage_mode TEXT NOT NULL, content_text TEXT NOT NULL)").format(sql.Identifier(table)))
            for session_id, artifact_id in artifacts.items():
                uri = f"rustfs://{h.settings.storage.rustfs_bucket}/{object_prefix}/{artifact_id}.json"
                cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,%s,'path_only','')").format(sql.Identifier(table)),
                    (artifact_id, session_id, uri))
                object_contents[uri] = artifact_id.encode()
            cur.execute(sql.SQL("INSERT INTO {} (thread_id,checkpoint_ns,checkpoint_id,parent_checkpoint_id,checkpoint,metadata) "
                "SELECT %s,'historical',checkpoint_id,'missing-parent',checkpoint,metadata FROM {} "
                "WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s").format(
                    sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoints"),
                    sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoints")),
                (orphan_thread, h.binding.thread_id, h.binding.checkpoint_namespace, root["configurable"]["checkpoint_id"]))
            cur.execute(sql.SQL("INSERT INTO {} (thread_id,checkpoint_ns,checkpoint_id,task_id,idx,channel,type,blob,task_path) "
                "SELECT %s,'pending-only',checkpoint_id,task_id,idx,channel,type,blob,task_path FROM {} "
                "WHERE thread_id=%s AND checkpoint_ns=%s").format(
                    sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoint_writes"),
                    sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoint_writes")),
                (write_only_thread, h.binding.thread_id, h.binding.checkpoint_namespace + "|task:child"))
        yield SimpleNamespace(h=h, second=second_binding, queued=queued_binding, references=references,
            root=root, left=left, right=right, child=child, other_checkpoint=other_checkpoint,
            orphan_thread=orphan_thread, write_only_thread=write_only_thread, artifacts=artifacts,
            object_contents=object_contents)
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


@pytest.mark.asyncio
async def test_database_inventory_captures_all_sessions_branches_and_namespaces_read_only(inventory_harness, monkeypatch):
    from src.runtime import framework_database_backup_inventory as inventory

    sample = inventory_harness
    h = sample.h
    observed = []
    original = inventory._model_evidence_objects

    def probe(cur, *args):
        cur.execute("SELECT pg_backend_pid() AS pid,current_setting('transaction_read_only') AS read_only, "
            "current_setting('transaction_isolation') AS isolation")
        observed.append(dict(cur.fetchone()))
        return original(cur, *args)

    monkeypatch.setattr(inventory, "_model_evidence_objects", probe)
    before = {binding.binding_id: (await h.calls.snapshot(binding)).model_dump(mode="json")
        for binding in (h.binding, sample.second)}
    result = await inventory.capture_database_backup_inventory(h.settings)
    assert set(result.session_ids) == {h.session_id, sample.second.session_id}
    assert {binding.binding_id for binding in result.runtime_bindings} == {
        h.binding.binding_id, sample.second.binding_id, sample.queued.binding_id}
    assert {item.reference for item in result.model_evidence_objects} == set(sample.references)
    assert {item.artifact_id for item in result.tool_artifact_references} == set(sample.artifacts.values())
    scopes = {(item.thread_id, item.checkpoint_namespace): item for item in result.checkpoint_scopes}
    assert len(scopes) == 5
    primary = scopes[h.binding.thread_id, h.binding.checkpoint_namespace]
    assert set(primary.checkpoint_parents) == {sample.root['configurable']['checkpoint_id'],
        sample.left['configurable']['checkpoint_id'], sample.right['configurable']['checkpoint_id']}
    assert primary.checkpoint_parents[sample.left['configurable']['checkpoint_id']] == sample.root['configurable']['checkpoint_id']
    assert primary.checkpoint_parents[sample.right['configurable']['checkpoint_id']] == sample.root['configurable']['checkpoint_id']
    assert [(item.channel, item.version) for item in primary.blobs] == [('payload', '1')]
    assert [(item.task_id, item.task_path) for item in primary.writes] == [('task-root', 'branch:root')]
    child = scopes[h.binding.thread_id, h.binding.checkpoint_namespace + '|task:child']
    assert child.binding_id == h.binding.binding_id and child.writes[0].task_id == 'task-child'
    assert scopes[sample.orphan_thread, 'historical'].binding_id is None
    assert scopes[sample.orphan_thread, 'historical'].unresolved_parent_ids == ('missing-parent',)
    pending_only = scopes[sample.write_only_thread, 'pending-only']
    assert pending_only.binding_id is None and pending_only.checkpoint_parents == {}
    assert pending_only.writes[0].task_id == 'task-child'
    assert scopes[sample.second.thread_id, sample.second.checkpoint_namespace].binding_id == sample.second.binding_id
    assert all(item['read_only'] == 'on' and item['isolation'] == 'repeatable read' for item in observed)
    assert len({item['pid'] for item in observed}) == 1
    assert before == {binding.binding_id: (await h.calls.snapshot(binding)).model_dump(mode="json")
        for binding in (h.binding, sample.second)}
    assert 'owner_token' not in result.model_dump_json() and 'lease_token' not in result.model_dump_json()


@pytest.mark.asyncio
async def test_database_inventory_captures_framework_task_retention_facts_without_private_payload(inventory_harness):
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    result = await capture_database_backup_inventory(inventory_harness.h.settings)

    assert result.task_activity_captured is True
    assert result.approval_activity_captured is True
    assert any(item.status == "queued" and item.operation == "message" for item in result.task_references)
    serialized = result.model_dump_json()
    assert "input_payload" not in serialized and "result_payload" not in serialized
    assert "lease_token" not in serialized and "owner_token" not in serialized


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["approval_binding", "approval_turn", "link_binding", "link_approval",
    "missing_link", "missing_declaration", "foreign_session"])
async def test_inventory_checks_native_approval_identity_before_redaction(projection_harness, drift, caplog):
    from src.runtime import framework_database_backup_inventory as inventory
    from tests.test_framework_approval_projection import prepare, projector
    from tests.test_framework_approval_receipts import link_pending_approval

    h = projection_harness
    original = await projector(h).project(h.owner.runtime_owner, prepare(h))
    sibling = "B" if original.link.tool_call_id == "A" else "A"
    legacy = await link_pending_approval(h, h.native, sibling)
    before = await inventory.capture_database_backup_inventory(h.settings)
    assert {(item.approval_id, item.binding_id) for item in before.approval_references} == {
        (original.approval.id, h.binding.binding_id), (legacy.link.approval_id, h.binding.binding_id)}
    assert all(item.status == "pending" for item in before.approval_references)
    assert "approval_scope_hash" not in before.model_dump_json()
    db = h.settings.database
    marker = "private-inventory-drift"
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        try:
            if drift == "missing_declaration":
                cur.execute(sql.SQL("UPDATE {} SET metadata=metadata-'framework_binding_id' WHERE id=%s")
                    .format(sql.Identifier(db.postgres_approval_table)), (original.approval.id,))
            elif drift == "foreign_session":
                cur.execute(sql.SQL("UPDATE {} SET session_id=%s WHERE id=%s")
                    .format(sql.Identifier(db.postgres_approval_table)), (str(uuid4()), original.approval.id))
            elif drift == "missing_link":
                # A business row claiming framework ownership without a native link.
                cur.execute(sql.SQL("INSERT INTO {0} SELECT (jsonb_populate_record(NULL::{0}, "
                    "to_jsonb(a) || jsonb_build_object('id', %s::text))).* FROM {0} a WHERE id=%s")
                    .format(sql.Identifier(db.postgres_approval_table)), (str(uuid4()), original.approval.id))
            else:
                linked = drift.startswith("link_")
                table = db.postgres_agent_task_table + "_interrupt" if linked else db.postgres_approval_table
                field = {"approval_binding": "framework_binding_id", "approval_turn": "turn_id",
                    "link_binding": "binding_id", "link_approval": "approval_id"}[drift]
                cur.execute(sql.SQL("UPDATE {0} SET {1}={1} || jsonb_build_object(%s::text,%s::text) WHERE {2}=%s")
                    .format(sql.Identifier(table), sql.Identifier("link" if linked else "metadata"),
                        sql.Identifier("approval_id" if linked else "id")), (field, marker, original.approval.id))
            assert cur.rowcount == 1
            with pytest.raises(inventory.BackupClosureError, match="approval binding") as failure:
                inventory._read_database_backup_inventory(h.settings, cur)
            assert "framework_inventory_binding_mismatch" in caplog.messages
            assert marker not in str(failure.value) and marker not in caplog.text
        finally:
            conn.rollback()
    after = await inventory.capture_database_backup_inventory(h.settings)
    assert after.approval_references == before.approval_references and h.native.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["owner_turn", "task_session", "task_turn", "task_release", "unknown_binding"])
async def test_inventory_rejects_drift_of_another_queued_task_before_publishing(inventory_harness, drift, caplog):
    from src.runtime import framework_database_backup_inventory as inventory
    from src.schemas.framework_release import FrameworkReleaseReference

    sample = inventory_harness
    settings, queued = sample.h.settings, sample.queued
    table = settings.database.postgres_agent_task_table
    changes = {
        "task_release": {"release_reference": FrameworkReleaseReference(
            archive_sha256="b" * 64, size_bytes=1234, source_revision="c" * 40)},
        "unknown_binding": {"binding_id": "missing-" + uuid4().hex},
    }
    original = await inventory.capture_database_backup_inventory(settings)
    task, = [row for row in original.task_references if row.binding_id == queued.binding_id]
    assert task.status == "queued" and queued in original.runtime_bindings
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        try:
            if drift == "owner_turn":
                cur.execute(sql.SQL("UPDATE {} SET turn_id=%s WHERE binding_id=%s RETURNING turn_id")
                    .format(sql.Identifier(inventory.runtime_owner_table(settings))), ("changed", queued.binding_id))
                assert cur.fetchone()["turn_id"] == "changed"
            elif drift in changes:
                # A freshly serialized, internally valid binding can disagree with its owner.
                changed = queued.model_copy(update=changes[drift])
                cur.execute(sql.SQL("UPDATE {} SET runtime_binding=%s::jsonb WHERE id=%s RETURNING runtime_binding")
                    .format(sql.Identifier(table)), (changed.model_dump_json(), task.task_id))
                assert inventory.RuntimeBinding.model_validate(cur.fetchone()["runtime_binding"]) == changed != queued
            else:
                column = "session_id" if drift == "task_session" else "turn_id"
                value = getattr(sample.second, column)
                cur.execute(sql.SQL("UPDATE {} SET {}=%s WHERE id=%s RETURNING {}")
                    .format(sql.Identifier(table), sql.Identifier(column), sql.Identifier(column)), (value, task.task_id))
                assert cur.fetchone()[column] == value != getattr(queued, column)
            with pytest.raises(inventory.BackupClosureError, match="binding"):
                inventory._read_database_backup_inventory(settings, cur)
            assert any(record.message == "framework_inventory_binding_mismatch" for record in caplog.records)
        finally:
            conn.rollback()
    after = await inventory.capture_database_backup_inventory(settings)
    assert after.runtime_bindings == original.runtime_bindings and after.task_references == original.task_references


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["ready", "invoking", "unknown"])
async def test_database_inventory_keeps_model_phase_and_composite_identity_read_only(inventory_harness, phase,caplog):
    import logging
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    caplog.set_level(logging.INFO,logger="src.runtime.framework_database_backup_inventory")
    sample=inventory_harness
    h=sample.h
    if phase!="ready":
        call,granted=await h.calls.start(h.owner.runtime_owner,"same-attempt-id")
        assert granted and call.phase=="invoking"
    if phase=="unknown":
        await h.calls.mark_unknown(h.owner.runtime_owner,"same-attempt-id",code="owned_observation_unconfirmed")
    bindings=(h.binding,sample.second)
    before={binding.binding_id:(await h.calls.snapshot(binding)).model_dump(mode="json") for binding in bindings}
    inventory=await capture_database_backup_inventory(h.settings)
    assert inventory.model_call_activity_captured
    references={(value.binding_id,value.attempt_id):value for value in inventory.model_call_references}
    assert set(references)=={(binding.binding_id,"same-attempt-id") for binding in bindings}
    original=references[h.binding.binding_id,"same-attempt-id"]
    assert original.phase==phase and original.owner_task_id==h.owner.id
    assert references[sample.second.binding_id,"same-attempt-id"].phase=="ready"
    assert before=={binding.binding_id:(await h.calls.snapshot(binding)).model_dump(mode="json") for binding in bindings}
    serialized=json.dumps([value.model_dump(mode="json") for value in references.values()])
    assert all(name not in serialized for name in ("request_sha256","observer_token","usage","response_observations","request_payload"))
    observed=[record for record in caplog.records if record.message=="framework_model_call_inventory_observed"]
    assert len(observed)==1 and observed[0].result_count==2 and observed[0].schema_reason=="captured"


@pytest.mark.asyncio
async def test_inventory_validates_bound_cleanup_before_redacting_sql_original(inventory_harness):
    from dataclasses import replace
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory
    from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
    from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
    from src.runtime.resource_lease_manager import ResourceLease
    from tests.test_resource_cleanup_worker import absence_observation, expired_lease

    settings = inventory_harness.h.settings.model_copy(deep=True)
    settings.database.postgres_resource_cleanup_table = "cleanup_inventory_" + uuid4().hex[:12]
    settings.database.postgres_resource_allocation_table = "allocation_inventory_" + uuid4().hex[:12]
    store = PostgresResourceCleanupStore(settings)
    allocations = PostgresResourceAllocationStore(settings)
    await store.initialize()
    await allocations.initialize()
    try:
        targets = {}
        for index, kind in enumerate(("intact", "missing", "changed", "foreign", "unproven",
                "absent", "foreign-namespace", "missing-binding-time")):
            allocation_id, target = uuid4().hex, uuid4().hex * 2
            targets[allocation_id] = target
            lease = replace(expired_lease("docker", f"slot-{index}", target),
                allocation_id=allocation_id, lease_token="private-inventory-lease")
            source = ResourceLease(**{k: getattr(lease, k) for k in ResourceLease.__dataclass_fields__
                if k != "lease_expire_at"}, lease_expire_at=datetime.now(timezone.utc) + timedelta(minutes=1))
            await allocations.prepare(allocation_id, source, namespace="qa:test", container_name="owned-" + kind)
            await allocations.bind(allocation_id, target)
            if kind == "missing":
                continue
            if kind == "foreign":
                lease = replace(lease, session_id="different")
            await store.begin(kind, lease, worker_id="cleanup")
            if kind in {"absent", "foreign-namespace"}:
                await store.complete_observed_absence(kind, lease, absence_observation(lease), namespace="qa:test")
            else:
                await store.finish(kind, worker_id="cleanup", status="completed", lease=lease)
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("UPDATE {} SET updated_at=updated_at + interval '1 second' WHERE task_id='changed'").format(store._table))
            cur.execute(sql.SQL("UPDATE {} SET record=record-'result_commit' WHERE task_id='unproven'").format(store._table))
            cur.execute(sql.SQL("UPDATE {} SET lease_namespace='qa:other' WHERE container_name='owned-foreign-namespace'")
                .format(allocations._table))
            cur.execute(sql.SQL("UPDATE {} SET bound_at=NULL WHERE container_name='owned-missing-binding-time'")
                .format(allocations._table))

        def originals():
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(sql.SQL("SELECT to_jsonb(r) AS original FROM {} r ORDER BY task_id").format(store._table))
                return cur.fetchall()

        before = originals()
        result = await capture_database_backup_inventory(settings)
        assert originals() == before
        assert "private-inventory-lease" not in result.model_dump_json()
        assert "result_commit" not in result.model_dump_json()
        assert {r.task_id: r.reconciliation_status for r in result.resource_cleanup_references} == {
            "intact": "completed", "changed": "drifted", "foreign": "drifted", "unproven": "drifted",
            "absent": "completed", "foreign-namespace": "drifted", "missing-binding-time": "unknown"}
        assert "qa:other" not in result.model_dump_json()
        assert {a.allocation_id: a.external_resource_id for a in result.resource_allocation_references} == targets
    finally:
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            for table in (store._queries, store._table, allocations._table):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(table))


@pytest.mark.asyncio
async def test_database_inventory_captures_resource_and_runner_retention_facts(inventory_harness, tmp_path):
    from src.application.compatibility.runner_journal import RunnerJournal
    from src.infrastructure.postgres_identifiers import derived_postgres_table, postgres_relation_sql
    from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
    from src.runtime.postgres_resource_cleanup_store import PostgresResourceCleanupStore
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    h = inventory_harness.h
    cleanup_table = "agent_test_cleanup_inventory_" + uuid4().hex[:12]
    query_table = derived_postgres_table(postgres_relation_sql((cleanup_table,)), "query")
    allocation_table = "agent_test_allocation_inventory_" + uuid4().hex[:12]
    h.settings.database.postgres_resource_cleanup_table = cleanup_table
    h.settings.database.postgres_resource_allocation_table = allocation_table
    now = datetime.now(timezone.utc)
    state_path = tmp_path / "runner-state.json"
    journal_path = tmp_path / "runner-journal.sqlite3"
    state_path.write_text(json.dumps({"schema_version": 1, "tasks": [{
        "task_id": "state-recovery", "status": "recovery_required",
        "assigned_runner_id": "runner-state", "metadata": {"assignment_id": "assignment-state"},
    }], "artifacts": []}), encoding="utf-8")
    journal = RunnerJournal(journal_path, base_url="http://runner", runner_id="runner-journal")
    try:
        journal.enqueue([{
            "task_id": "journal-unknown", "dispatch_id": "dispatch", "plan_id": "plan",
            "environment_id": "env", "metadata": {"assignment_id": "assignment-journal"},
        }])
    finally:
        journal.close()
    try:
        cleanup_store = PostgresResourceCleanupStore(h.settings)
        allocation_store = PostgresResourceAllocationStore(h.settings)
        await cleanup_store.initialize()
        await allocation_store.initialize()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s::jsonb,'failed','worker',2,'Timeout',%s,NULL)").format(sql.Identifier(cleanup_table)),
                ("cleanup-unknown", json.dumps({"resource_id": "resource-1", "resource_type": "docker",
                    "external_resource_id": "container-1", "allocation_id": "allocation-1",
                    "lease_token": "private", "command": "private"}), now))
            cur.execute(sql.SQL("INSERT INTO {} (query_id,task_id,request,requested_at) VALUES (%s,%s,%s::jsonb,%s)").format(sql.Identifier(query_table)),
                ("query-unknown", "cleanup-unknown", json.dumps({"private_target": "private", "command": "private"}), now))
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,%s::jsonb,%s,NULL,%s,NULL)").format(sql.Identifier(allocation_table)),
                ("allocation-1", "namespace", json.dumps({"resource_id": "resource-1", "resource_type": "docker",
                    "external_resource_id": "container-1", "lease_token": "private"}), "container-name", now))
        result = await capture_database_backup_inventory(h.settings, runner_state_paths=(state_path,), runner_journal_paths=(journal_path,))
        cleanup = {item.task_id: item for item in result.resource_cleanup_references}
        allocations = {item.allocation_id: item for item in result.resource_allocation_references}
        assert result.resource_cleanup_activity_captured and result.resource_allocation_activity_captured
        assert cleanup["cleanup-unknown"].reconciliation_status == "unknown"
        assert result.resource_cleanup_query_activity_captured
        assert result.resource_cleanup_query_references[0].status == "pending"
        assert allocations["allocation-1"].state == "unbound"
        assert allocations["allocation-1"].external_resource_id == "container-1"
        assert {item.task_id for item in result.runner_reconciliation_references} == {
            "state-recovery", "journal-unknown"}
        assert all(item.status == "unknown" for item in result.runner_reconciliation_references)
        serialized = result.model_dump_json()
        assert "lease_token" not in serialized and "command" not in serialized
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(sql.Identifier(cleanup_table)))
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(sql.Identifier(query_table)))
            cur.execute(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(sql.Identifier(allocation_table)))


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [None, "emb", "replica", "query", "repair"])
async def test_database_inventory_captures_memory_retention_journals(inventory_harness, drift, caplog):
    from src.infrastructure.postgres_identifiers import derived_postgres_table, postgres_relation_sql
    from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
    from src.runtime.framework_consistent_backup import BackupClosureError
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    h = inventory_harness.h
    settings = h.settings.model_copy(deep=True)
    settings.database.postgres_memory_table = "inventory_memory_" + uuid4().hex[:12]
    relation = postgres_relation_sql((settings.database.postgres_memory_table,))
    tables = {
        "emb": derived_postgres_table(relation, "emb_ops"),
        "replica": derived_postgres_table(relation, "vec_replicas"),
        "query": derived_postgres_table(relation, "vec_queries"),
        "repair": derived_postgres_table(relation, "vec_repairs"),
    }
    now = datetime.now(timezone.utc)
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE TABLE {} (operation_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL, source_updated_at TIMESTAMPTZ NOT NULL, record JSONB NOT NULL)").format(sql.Identifier(tables["emb"])))
            cur.execute(sql.SQL("CREATE TABLE {} (replica_operation_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL, source_updated_at TIMESTAMPTZ NOT NULL, redis_sha256 TEXT NOT NULL, record JSONB NOT NULL)").format(sql.Identifier(tables["replica"])))
            cur.execute(sql.SQL("CREATE TABLE {} (query_id TEXT PRIMARY KEY, replica_operation_id TEXT NOT NULL, record JSONB NOT NULL)").format(sql.Identifier(tables["query"])))
            cur.execute(sql.SQL("CREATE TABLE {} (repair_id TEXT PRIMARY KEY, replica_operation_id TEXT NOT NULL, record JSONB NOT NULL)").format(sql.Identifier(tables["repair"])))
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,%s,%s::jsonb)").format(sql.Identifier(tables["emb"])),
                ("emb-op", "memory-1", now, json.dumps({"status": "unknown", "started_at": now.isoformat()})))
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,%s,%s,%s::jsonb)").format(sql.Identifier(tables["replica"])),
                ("replica-op", "memory-1", now, "a" * 64, json.dumps({"status": "intent_recorded", "intent_at": now.isoformat()})))
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,%s::jsonb)").format(sql.Identifier(tables["query"])),
                ("query-1", "replica-op", json.dumps({"status": "requested", "requested_at": now.isoformat(),
                    "request": {"source_observation": {"memory_id": "memory-1"}}})))
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,%s::jsonb)").format(sql.Identifier(tables["repair"])),
                ("repair-1", "replica-op", json.dumps({"status": "unknown", "requested_at": now.isoformat(),
                    "request": {"source_observation": {"memory_id": "memory-1"}}})))
        if drift:
            path = ["memory_id"] if drift in {"emb", "replica"} else ["request", "source_observation", "memory_id"]
            changed = None if drift == "query" else "different-memory"
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(sql.SQL("UPDATE {} SET record=jsonb_set(record,%s,%s::jsonb) RETURNING record")
                    .format(sql.Identifier(tables[drift])), (path, json.dumps(changed)))
                observed = cur.fetchone()["record"]
                for field in path:
                    observed = observed[field]
                assert observed == changed
            with pytest.raises(BackupClosureError, match="Memory"):
                await capture_database_backup_inventory(settings)
            assert any(record.message == "framework_inventory_memory_identity_invalid" for record in caplog.records)
            return
        incomplete = await capture_database_backup_inventory(settings)
        assert not incomplete.table_presence["memory"] and not incomplete.memory_activity_captured
        assert len(incomplete.memory_references) == 4
        assert {row.memory_id for row in incomplete.memory_references} == {"memory-1"}
        await PostgresVectorMemoryStore(settings).initialize()
        result = await capture_database_backup_inventory(settings)
        assert result.table_presence["memory"] and result.memory_references == incomplete.memory_references
        assert result.memory_activity_captured is True
        assert {item.source_kind for item in result.memory_references} == {
            "embedding_operation", "vector_replica", "vector_query", "vector_repair"}
        assert {item.operation_id for item in result.memory_references} == {
            "emb-op", "replica-op"}
        assert {item.entry_id for item in result.memory_references} == {
            "emb-op", "replica-op", "query-1", "repair-1"}
        serialized = result.model_dump_json()
        assert '"record":' not in serialized and '"embedding":' not in serialized
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in (*tables.values(), settings.database.postgres_memory_table):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


@pytest.mark.asyncio
async def test_inventory_keeps_real_memory_receipts_and_pending_replica_requests(inventory_harness, memory_backfill):
    from src.application.context.memory_runtime_service import MemoryRuntimeService
    from src.infrastructure.redis_vector_store import RedisVectorStore
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory
    from src.schemas.memory import MemoryWriteRequest
    from src.schemas.memory_embedding_backfill import backfill_operation_id
    from tests.test_memory_embedding_backfill_receipts import Provider

    settings = inventory_harness.h.settings.model_copy(deep=True)
    settings.database.postgres_memory_table = memory_backfill.settings.database.postgres_memory_table
    store = memory_backfill.store
    provider = Provider()
    point = await store.write(MemoryWriteRequest(content="private-inventory-source"))
    service = MemoryRuntimeService(store, embedding_runtime_service=provider)
    assert (await service.backfill_missing_embeddings(execute=True))["updated"] == 1
    embedding_id = backfill_operation_id(point.id, point.updated_at)
    source = await store.get_vector_record(point.id)
    vector = RedisVectorStore(settings.database.redis_url)
    try:
        # Freeze the configured target only. No replica publication or repair I/O.
        target = vector.memory_replica_target(source)
        receipt = await store.record_vector_replica_observation(source, target, verified=False)
        operation_id = receipt.replica_operation_id
        snapshot = await store.load_vector_replica_diagnostic(operation_id)
        query, created = await store.begin_vector_replica_target_query(snapshot, "inventory-query")
        assert created
        repair, created = await store.begin_vector_replica_repair(snapshot, "inventory-repair")
        assert created

        facts = await capture_database_backup_inventory(settings)
        assert facts.memory_activity_captured and len(facts.memory_references) == 4
        assert {row.memory_id for row in facts.memory_references} == {point.id}
        assert {(row.source_kind, row.operation_id, row.entry_id, row.status) for row in facts.memory_references} == {
            ("embedding_operation", embedding_id, embedding_id, "completed"),
            ("vector_replica", operation_id, operation_id, "intent_recorded"),
            ("vector_query", operation_id, query.query_id, "requested"),
            ("vector_repair", operation_id, repair.repair_id, "requested"),
        }
        assert "private-inventory-source" not in facts.model_dump_json()
        assert await store.get_vector_replica_target_query(operation_id, query.query_id) == query
        assert await store.get_vector_replica_repair(operation_id, repair.repair_id) == repair
        assert await store.get_vector_replica_receipt(operation_id) == receipt
        assert len(provider.calls) == 1
    finally:
        await vector.close()
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            for journal in (store._vector_replica_queries, store._vector_replica_repairs, store._vector_replica_operations):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(journal.table)))


@pytest.mark.asyncio
async def test_database_inventory_captures_current_and_historical_api_document_assets(inventory_harness):
    from src.schemas.api_docs import ApiDocRecord, ApiDocVersionRecord, ApiDocumentAsset
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    h = inventory_harness.h
    table = 'agent_test_api_doc_inventory_' + uuid4().hex[:12]
    h.settings.database.postgres_api_doc_table = table
    now = datetime.now(timezone.utc)
    current_version_id = str(uuid4())
    historical_version_id = str(uuid4())

    def asset(asset_id, content, *, version_id, kind='derived'):
        return ApiDocumentAsset(id=asset_id, version_id=version_id, kind=kind, filename=asset_id + '.bin',
            content_type='application/octet-stream', size_bytes=len(content), sha256=hashlib.sha256(content).hexdigest(),
            storage_uri=f'rustfs://{h.settings.storage.rustfs_bucket}/api-docs/{asset_id}',
            bucket=h.settings.storage.rustfs_bucket, object_name=f'api-docs/{asset_id}', created_at=now,
            reason='inventory-fixture')

    original_id, derived_id, historical_id = str(uuid4()), str(uuid4()), str(uuid4())
    original = asset(original_id, b'', version_id=current_version_id, kind='original')
    derived = asset(derived_id, b'derived', version_id=current_version_id)
    historical = asset(historical_id, b'history', version_id=historical_version_id)
    record = ApiDocRecord(id=str(uuid4()), current_version_id=current_version_id, version_number=1,
        title='Inventory document', filename='document.json', source='test', content_type='application/json',
        size_bytes=0, storage_uri=original.storage_uri, original_asset=original, derived_assets=[derived],
        uploaded_at=now, updated_at=now)
    historical_record = record.model_copy(update={'current_version_id': historical_version_id, 'version_number': 0,
        'derived_assets': [historical], 'storage_uri': historical.storage_uri})
    version = ApiDocVersionRecord(id=historical_version_id, document_id=record.id, version=1,
        parent_version_id=None, created_at=now, snapshot=historical_record)
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY, project_id UUID NULL, updated_at TIMESTAMPTZ NOT NULL, record JSONB NOT NULL)").format(sql.Identifier(table)))
            cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY, document_id UUID NOT NULL, version INTEGER NOT NULL, record JSONB NOT NULL)").format(sql.Identifier(table + '_versions')))
            cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY, document_id UUID NOT NULL, record JSONB NOT NULL)").format(sql.Identifier(table + '_assets')))
            cur.execute(sql.SQL("CREATE TABLE {} (document_id UUID NOT NULL, request_id TEXT NOT NULL, record JSONB NOT NULL)").format(sql.Identifier(table + '_submissions')))
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,NULL,%s,%s::jsonb)").format(sql.Identifier(table)), (record.id, now, record.model_dump_json()))
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,%s,%s::jsonb)").format(sql.Identifier(table + '_versions')), (version.id, record.id, version.version, version.model_dump_json()))
            for item in (original, derived, historical):
                cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,%s::jsonb)").format(sql.Identifier(table + '_assets')), (item.id, record.id, item.model_dump_json()))
        facts = await capture_database_backup_inventory(h.settings)
        refs = {item.asset_id: item for item in facts.api_document_references}
        assert set(refs) == {original_id, derived_id, historical_id}
        assert refs[original_id].size_bytes == 0 and refs[original_id].version_id == current_version_id
        assert refs[historical_id].version_id == historical_version_id
        assert all(item.storage_uri.startswith('rustfs://') for item in refs.values())
        assert 'owner_token' not in facts.model_dump_json() and 'lease_token' not in facts.model_dump_json()
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for suffix in ('_submissions', '_assets', '_versions', ''):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(sql.Identifier(table + suffix)))


@pytest.mark.asyncio
async def test_database_inventory_captures_document_operation_snapshots_and_failure_artifacts(inventory_harness):
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    h = inventory_harness.h
    prefix = h.settings.database.postgres_api_doc_table + '_operation_' + uuid4().hex[:10]
    h.settings.database.postgres_api_doc_table = prefix
    tables = [f'{prefix}_parse_tasks', f'{prefix}_parse_snapshots', f'{prefix}_diff_tasks',
        f'{prefix}_diff_snapshots', f'{prefix}_impact_tasks', f'{prefix}_impact_snapshots']
    snapshot_id, task_id = str(uuid4()), str(uuid4())
    snapshot_uri = f'rustfs://{h.settings.storage.rustfs_bucket}/operations/{snapshot_id}.json'
    failure_uri = f'rustfs://{h.settings.storage.rustfs_bucket}/operations/{task_id}.stderr'
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in tables:
                column = 'record' if table.endswith('_snapshots') else 'failure_artifact'
                cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY, {} JSONB NULL)").format(
                    sql.Identifier(table), sql.Identifier(column)))
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s::jsonb)").format(sql.Identifier(f'{prefix}_parse_snapshots')),
                (snapshot_id, json.dumps({'storage_uri': snapshot_uri, 'sha256': hashlib.sha256(b'snapshot').hexdigest(), 'size_bytes': 8})))
            cur.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s::jsonb)").format(sql.Identifier(f'{prefix}_parse_tasks')),
                (task_id, json.dumps({'storage_uri': failure_uri, 'sha256': hashlib.sha256(b'failure').hexdigest(), 'size_bytes': 7})))
        facts = await capture_database_backup_inventory(h.settings)
        refs = {(item.operation, item.source_kind, item.storage_uri, item.size_bytes)
            for item in facts.document_operation_references}
        assert refs == {('parse', 'snapshot', snapshot_uri, 8), ('parse', 'failure_artifact', failure_uri, 7)}
        assert 'owner_token' not in facts.model_dump_json() and 'lease_token' not in facts.model_dump_json()
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {} CASCADE").format(sql.Identifier(table)))


@pytest.mark.asyncio
async def test_database_inventory_captures_case_generation_objects(inventory_harness):
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    h = inventory_harness.h
    prefix = h.settings.database.postgres_api_doc_table + '_generation_' + uuid4().hex[:10]
    h.settings.database.postgres_api_doc_table = prefix
    groups, tasks, retries = (f'{prefix}_case_gen_{suffix}' for suffix in ('groups', 'tasks', 'retries'))
    now = datetime.now(timezone.utc)

    def reference(label):
        content = label.encode()
        return {'storage_uri': f'rustfs://{h.settings.storage.rustfs_bucket}/generation/{label}.json',
            'sha256': hashlib.sha256(content).hexdigest(), 'size_bytes': len(content)}

    group_id, task_id, retry_id = (str(uuid4()) for _ in range(3))
    scope, response, receipt_response, retry_response = (reference(label)
        for label in ('scope', 'response', 'receipt-response', 'retry-response'))
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL('CREATE TABLE {} (id UUID PRIMARY KEY, record JSONB NOT NULL)').format(sql.Identifier(groups)))
            cur.execute(sql.SQL('CREATE TABLE {} (id UUID PRIMARY KEY, checkpoint JSONB NULL)').format(sql.Identifier(tasks)))
            cur.execute(sql.SQL('CREATE TABLE {} (id UUID PRIMARY KEY, record JSONB NOT NULL)').format(sql.Identifier(retries)))
            cur.execute(sql.SQL('INSERT INTO {} VALUES (%s,%s::jsonb)').format(sql.Identifier(groups)),
                (group_id, json.dumps({'scope': scope, 'created_at': now.isoformat()})))
            cur.execute(sql.SQL('INSERT INTO {} VALUES (%s,%s::jsonb)').format(sql.Identifier(tasks)),
                (task_id, json.dumps({'phase': 'result_saved', 'response': response,
                    'receipt': {'response': receipt_response}})))
            cur.execute(sql.SQL('INSERT INTO {} VALUES (%s,%s::jsonb)').format(sql.Identifier(retries)),
                (retry_id, json.dumps({'response': retry_response, 'created_at': now.isoformat()})))
        facts = await capture_database_backup_inventory(h.settings)
        refs = {(item.source_kind, item.source_id, item.storage_uri, item.size_bytes)
            for item in facts.generation_object_references}
        assert refs == {
            ('group_scope', group_id, scope['storage_uri'], scope['size_bytes']),
            ('task_response', task_id, response['storage_uri'], response['size_bytes']),
            ('task_receipt', task_id, receipt_response['storage_uri'], receipt_response['size_bytes']),
            ('retry_response', retry_id, retry_response['storage_uri'], retry_response['size_bytes']),
        }
        assert all(set(item.model_dump()) == {'source_kind', 'source_id', 'storage_uri', 'sha256', 'size_bytes'}
            for item in facts.generation_object_references)
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in (retries, tasks, groups):
                cur.execute(sql.SQL('DROP TABLE IF EXISTS {} CASCADE').format(sql.Identifier(table)))


@pytest.mark.asyncio
async def test_database_inventory_captures_deep_document_impact_objects(inventory_harness):
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    h = inventory_harness.h
    prefix = h.settings.database.postgres_api_doc_table + '_impact_deep_' + uuid4().hex[:10]
    h.settings.database.postgres_api_doc_table = prefix
    tables = {
        'tasks': f'{prefix}_impact_tasks', 'calls': f'{prefix}_impact_calls',
        'responses': f'{prefix}_impact_response_checks', 'manifests': f'{prefix}_impact_manifests',
        'plans': f'{prefix}_impact_reasoning_plans',
    }

    def reference(label):
        content = label.encode()
        return {'storage_uri': f'rustfs://{h.settings.storage.rustfs_bucket}/impact-deep/{label}.json',
            'sha256': hashlib.sha256(content).hexdigest(), 'size_bytes': len(content)}

    task_id, call_id = str(uuid4()), str(uuid4())
    values = {label: reference(label) for label in ('input', 'request', 'response', 'result', 'manifest', 'plan')}
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL('CREATE TABLE {} (id UUID PRIMARY KEY, input_checkpoint JSONB NULL, failure_artifact JSONB NULL)').format(
                sql.Identifier(tables['tasks'])))
            cur.execute(sql.SQL('CREATE TABLE {} (id UUID PRIMARY KEY, record JSONB NOT NULL)').format(sql.Identifier(tables['calls'])))
            cur.execute(sql.SQL('CREATE TABLE {} (call_id UUID NOT NULL, validator_version TEXT NOT NULL, record JSONB NOT NULL)').format(
                sql.Identifier(tables['responses'])))
            cur.execute(sql.SQL('CREATE TABLE {} (task_id UUID PRIMARY KEY, record JSONB NOT NULL)').format(sql.Identifier(tables['manifests'])))
            cur.execute(sql.SQL('CREATE TABLE {} (task_id UUID PRIMARY KEY, record JSONB NOT NULL)').format(sql.Identifier(tables['plans'])))
            cur.execute(sql.SQL('INSERT INTO {} VALUES (%s,%s::jsonb,NULL)').format(sql.Identifier(tables['tasks'])),
                (task_id, json.dumps(values['input'])))
            cur.execute(sql.SQL('INSERT INTO {} VALUES (%s,%s::jsonb)').format(sql.Identifier(tables['calls'])),
                (call_id, json.dumps({'request': values['request'], 'response': values['response']})))
            cur.execute(sql.SQL('INSERT INTO {} VALUES (%s,%s,%s::jsonb)').format(sql.Identifier(tables['responses'])),
                (call_id, 'impact-response-validator-v1', json.dumps({'result': values['result']})))
            cur.execute(sql.SQL('INSERT INTO {} VALUES (%s,%s::jsonb)').format(sql.Identifier(tables['manifests'])),
                (task_id, json.dumps(values['manifest'])))
            cur.execute(sql.SQL('INSERT INTO {} VALUES (%s,%s::jsonb)').format(sql.Identifier(tables['plans'])),
                (task_id, json.dumps(values['plan'])))
        facts = await capture_database_backup_inventory(h.settings)
        refs = {(item.source_kind, item.source_id, item.storage_uri)
            for item in facts.document_operation_references}
        assert refs == {
            ('input_checkpoint', task_id, values['input']['storage_uri']),
            ('call_request', call_id, values['request']['storage_uri']),
            ('call_response', call_id, values['response']['storage_uri']),
            ('response_result', f'{call_id}:impact-response-validator-v1', values['result']['storage_uri']),
            ('manifest', task_id, values['manifest']['storage_uri']),
            ('reasoning_plan', task_id, values['plan']['storage_uri']),
        }
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            for table in tables.values():
                cur.execute(sql.SQL('DROP TABLE IF EXISTS {} CASCADE').format(sql.Identifier(table)))


@pytest.mark.asyncio
@pytest.mark.parametrize('variant', ['absolute', 'relative_root', 'relative_path', 'empty', 'missing', 'directory', 'outside', 'uri'])
async def test_database_inventory_discovers_local_tool_artifact_files(inventory_harness, storage, tmp_path, variant, request):
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    h = inventory_harness.h
    root = tmp_path / 'artifacts'
    source_root = Path(sys.modules[ArtifactStorageService.__module__].__file__).resolve().parents[2]
    if variant in {'relative_root', 'relative_path'}:
        # Windows relative paths must share a volume with their actual resolver.
        base = source_root.parent if variant == 'relative_root' else Path.cwd()
        if tmp_path.drive != base.drive:
            local = TemporaryDirectory(prefix='qa-inventory-', dir=base)
            request.addfinalizer(local.cleanup)
            root = Path(local.name) / 'artifacts'
    root.mkdir()
    h.settings.storage.artifact_root_dir = os.path.relpath(root, source_root) if variant == 'relative_root' else str(root)
    local_file = root / 'compatibility' / 'artifact.log'
    local_file.parent.mkdir()
    content = b'' if variant == 'empty' else b'local runner evidence'
    if variant == 'outside':
        local_file = tmp_path / 'outside.log'
    if variant == 'directory':
        local_file.mkdir()
    elif variant != 'missing':
        local_file.write_bytes(content)
    path = os.path.relpath(local_file) if variant == 'relative_path' else str(local_file)
    if variant == 'relative_root':
        assert not Path(h.settings.storage.artifact_root_dir).is_absolute()
    if variant == 'relative_path':
        assert not Path(path).is_absolute()
    if variant == 'uri':
        path = 'https://invalid.local/artifact'
    table = 'agent_test_local_artifact_' + uuid4().hex[:12]
    h.settings.database.postgres_tool_artifact_table = table
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL('CREATE TABLE {} (id TEXT PRIMARY KEY, session_id TEXT NOT NULL, path TEXT NOT NULL, '
                'storage_mode TEXT NOT NULL, content_text TEXT NOT NULL)').format(sql.Identifier(table)))
            cur.execute(sql.SQL('INSERT INTO {} VALUES (%s,%s,%s,%s,%s)').format(sql.Identifier(table)),
                ('local-artifact', h.session_id, path, 'path_only', ''))
        facts = await capture_database_backup_inventory(h.settings)
        refs = {item.artifact_id: item for item in facts.local_file_references}
        item = refs['local-artifact']
        assert item.path == path and facts.tool_artifact_references[0].path == path
        expected = {'missing': 'missing', 'directory': 'not_file', 'outside': 'outside_root', 'uri': 'unsupported_uri'}.get(variant, 'present')
        assert item.status == expected
        if expected == 'present':
            assert item.size_bytes == len(content) and item.sha256 == hashlib.sha256(content).hexdigest()
        else:
            assert item.size_bytes is None and item.sha256 is None
        # Present local bytes belong to the paired local archive, never RustFS.
        # The inventory fixture also has model objects; retain and archive them
        # through the existing production storage adapter with a fake S3 port.
        service, client = storage
        for uri, value in inventory_harness.object_contents.items():
            bucket, key = uri[len('rustfs://'):].split('/', 1)
            client.values[bucket, key] = value, 'application/json'
        from src.runtime.framework_database_backup_inventory import backup_database_inventory_objects
        if expected == 'present':
            result = await backup_database_inventory_objects(service, facts, tmp_path / 'objects.zip',
                bucket_name=h.settings.storage.rustfs_bucket)
            from src.runtime.framework_object_backup import validate_framework_object_archive
            archived = validate_framework_object_archive(tmp_path / 'objects.zip', result)
            assert {(ref.storage_uri, ref.sha256, ref.size_bytes) for ref in archived.objects} == {
                (ref.reference.storage_uri, ref.reference.sha256, ref.reference.size_bytes)
                for ref in facts.model_evidence_objects}
            assert result.object_count == len(facts.model_evidence_objects) == len(client.gets)
        else:
            with pytest.raises(ValueError, match='restorable object reference'):
                await backup_database_inventory_objects(service, facts, tmp_path / 'objects.zip',
                    bucket_name=h.settings.storage.rustfs_bucket)
            assert not (tmp_path / 'objects.zip').exists() and not client.gets
        if variant == 'absolute':
            output = tmp_path / 'local-inventory.json'
            environment = {key: value for key, value in os.environ.items()
                if key.upper().split('__')[0] not in {'DATABASE', 'STORAGE', 'DEEP_AGENTS'}}
            environment.update(DATABASE=h.settings.database.model_dump_json(), STORAGE=h.settings.storage.model_dump_json(),
                DEEP_AGENTS=h.settings.deep_agents.model_dump_json())
            observed = await asyncio.to_thread(subprocess.run, [sys.executable, '-m', 'src.cli.framework_database_backup_inventory',
                '--postgres-database', h.settings.database.postgres_database, '--output', str(output)],
                env=environment, capture_output=True, timeout=60)
            (tmp_path / 'local-capture.stdout').write_bytes(observed.stdout)
            (tmp_path / 'local-capture.stderr').write_bytes(observed.stderr)
            assert observed.returncode == 0, (observed.stdout, observed.stderr)
            assert json.loads(observed.stdout)['local_file_reference_count'] == 1
            assert 'local runner evidence' not in observed.stdout.decode() + observed.stderr.decode()
            assert json.loads(output.read_bytes())['local_file_references'] == [item.model_dump(mode='json')]
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL('DROP TABLE IF EXISTS {} CASCADE').format(sql.Identifier(table)))


@pytest.mark.parametrize('status,digest,size', [('present', None, None), ('missing', 'a' * 64, 10), ('present', 'a' * 64, -1)])
def test_local_file_reference_rejects_incomplete_observation(status, digest, size):
    from src.runtime.framework_database_backup_inventory import FrameworkLocalFileReference

    with pytest.raises(ValueError):
        FrameworkLocalFileReference(artifact_id='artifact', path='relative.log', status=status, sha256=digest, size_bytes=size)


@pytest.mark.parametrize('failure', ['changed', 'unreadable'])
def test_local_file_observation_never_publishes_unstable_or_unreadable_digest(tmp_path, monkeypatch, caplog, failure):
    from src.runtime import framework_database_backup_inventory as inventory

    path = tmp_path / 'evidence.log'
    path.write_bytes(b'original')
    artifact = SimpleNamespace(artifact_id='local-observation', path=str(path))
    if failure == 'changed':
        digest_file = inventory.hashlib.file_digest
        def changing_file(stream, algorithm):
            digest = digest_file(stream, algorithm)
            path.write_bytes(b'changed-after-read')
            return digest
        monkeypatch.setattr(inventory.hashlib, 'file_digest', changing_file)
    else:
        open_file = Path.open
        def denied_file(target, *args, **kwargs):
            if target == path:
                raise PermissionError('PRIVATE_LOCAL_EVIDENCE')
            return open_file(target, *args, **kwargs)
        monkeypatch.setattr(Path, 'open', denied_file)
    result = inventory._observe_local_tool_artifact(artifact, tmp_path)
    assert result.status == ('changed_during_read' if failure == 'changed' else 'unreadable')
    assert result.sha256 is None and result.size_bytes is None
    assert 'PRIVATE_LOCAL_EVIDENCE' not in caplog.text


@pytest.mark.asyncio
async def test_independent_inventory_cli_publishes_private_facts_without_provider_or_restore(inventory_harness, tmp_path):
    from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory

    h = inventory_harness.h
    output = tmp_path / 'database-inventory.json'
    env = {key: value for key, value in os.environ.items()
        if key.upper().split('__')[0] not in {'DATABASE', 'DEEP_AGENTS'}}
    env.update(DATABASE=h.settings.database.model_dump_json(), DEEP_AGENTS=h.settings.deep_agents.model_dump_json())
    args = [sys.executable, '-m', 'src.cli.framework_database_backup_inventory',
        '--postgres-database', h.settings.database.postgres_database, '--output', str(output)]
    result = await asyncio.to_thread(subprocess.run, args, env=env,
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=60)
    (tmp_path/'capture.stdout').write_bytes(result.stdout)
    (tmp_path/'capture.stderr').write_bytes(result.stderr)
    assert result.returncode == 0, (result.stdout, result.stderr)
    counts = json.loads(result.stdout)
    assert counts['session_count'] == 2 and counts['binding_count'] == 3
    assert counts['checkpoint_scope_count'] == 5 and counts['unbound_scope_count'] == 2
    assert counts['inventory_sha256'] == hashlib.sha256(output.read_bytes()).hexdigest()
    assert counts["inventory_schema_version"]==5
    assert counts["model_call_activity_captured"] and counts["model_call_reference_count"]==2
    assert "approval_application_captured" in counts
    facts = FrameworkDatabaseBackupInventory.model_validate_json(output.read_bytes())
    assert len(facts.model_evidence_objects) == 2 and len(facts.tool_artifact_references) == 2
    assert b'rustfs://' not in result.stdout + result.stderr
    original = output.read_bytes()
    repeated = await asyncio.to_thread(subprocess.run, args, env=env,
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=60)
    assert repeated.returncode == 1 and output.read_bytes() == original
    assert b'FileExistsError' in repeated.stderr
    assert b'framework_database_backup_inventory_captured' not in repeated.stderr


@pytest.mark.asyncio
async def test_inventory_keeps_one_snapshot_when_another_connection_commits_mid_capture(inventory_harness, monkeypatch):
    from src.runtime import framework_database_backup_inventory as inventory

    h = inventory_harness.h
    original = inventory._model_evidence_objects
    committed = False

    def concurrent_commit(cur, *args):
        nonlocal committed
        if not committed:
            with postgres_connect(h.settings) as writer, writer.cursor() as write:
                write.execute(sql.SQL("INSERT INTO {} VALUES (%s,%s,%s,'inline_text','concurrent body')")
                    .format(sql.Identifier(h.settings.database.postgres_tool_artifact_table)),
                    ('concurrent-artifact', h.session_id, 'inline://concurrent-artifact'))
            committed = True
        return original(cur, *args)

    monkeypatch.setattr(inventory, '_model_evidence_objects', concurrent_commit)
    first = await inventory.capture_database_backup_inventory(h.settings)
    assert committed and {item.artifact_id for item in first.tool_artifact_references} == {
        'artifact-first', 'artifact-second'}
    second = await inventory.capture_database_backup_inventory(h.settings)
    assert {item.artifact_id for item in second.tool_artifact_references} == {
        'artifact-first', 'artifact-second', 'concurrent-artifact'}


def test_inventory_file_is_atomic_and_does_not_replace_existing_evidence(tmp_path):
    from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory, write_database_backup_inventory

    facts = FrameworkDatabaseBackupInventory(source_database='explicit-test', checkpoint_schema='checkpoints',
        observed_at=datetime.now(timezone.utc), database_snapshot='1:1:', source_tables={}, table_presence={},
        session_ids=(), runtime_bindings=(), artifact_sessions={}, checkpoint_scopes=(),
        model_evidence_objects=(), tool_artifact_references=())
    path = tmp_path/'inventory.json'
    digest = write_database_backup_inventory(path, facts)
    original = path.read_bytes()
    assert hashlib.sha256(original).hexdigest() == digest
    with pytest.raises(FileExistsError):
        write_database_backup_inventory(path, facts)
    assert path.read_bytes() == original and not list(tmp_path.glob('.framework-closure-*'))


def test_runner_artifact_references_read_json_state_and_sqlite_journal_without_private_bodies(tmp_path):
    from src.application.compatibility.runner_journal import RunnerJournal
    from src.runtime.framework_database_backup_inventory import capture_runner_artifact_references

    local_path = tmp_path / "runner-evidence.log"
    local_content = b"runner evidence"
    local_path.write_bytes(local_content)
    local_digest = hashlib.sha256(local_content).hexdigest()
    state_path = tmp_path / "runner_state.json"
    state_path.write_text(json.dumps({
        "schema_version": 1,
        "runners": [],
        "tasks": [{
            "task_id": "state-task",
            "artifacts": [{
                "artifact_id": "state-local",
                "task_id": "state-task",
                "dispatch_id": "dispatch",
                "plan_id": "plan",
                "runner_id": "runner-state",
                "environment_id": "env",
                "type": "runner_log",
                "uri": "/api/v1/compatibility/artifacts/state-local/content",
                "metadata": {"local_path": str(local_path), "size_bytes": len(local_content),
                    "sha256": local_digest, "private_body": "do-not-export"},
                "created_at": "2026-11-15T00:00:00Z",
            }],
        }],
        "artifacts": [],
        "private_result": "do-not-export",
    }, ensure_ascii=False), encoding="utf-8")

    journal_path = tmp_path / "runner.sqlite3"
    journal = RunnerJournal(journal_path, base_url="http://runner", runner_id="runner-client")
    try:
        journal.enqueue([{
            "task_id": "journal-task",
            "dispatch_id": "dispatch",
            "plan_id": "plan",
            "environment_id": "env",
            "metadata": {"assignment_id": "assignment"},
            "artifacts": [{
                "artifact_id": "journal-remote",
                "uri": "rustfs://runner-bucket/journal/evidence.json",
                "type": "runner_log",
                "metadata": {"sha256": "a" * 64, "size_bytes": 17, "private_body": "do-not-export"},
            }],
            "private_result": "do-not-export",
        }])
    finally:
        journal.close()

    references = capture_runner_artifact_references(
        state_paths=(state_path,), journal_paths=(journal_path,), local_roots=(tmp_path,))
    by_id = {item.artifact_id: item for item in references}
    assert by_id["state-local"].source_kind == "server_state"
    assert by_id["state-local"].status == "present"
    assert by_id["state-local"].sha256 == local_digest
    assert by_id["state-local"].size_bytes == len(local_content)
    assert by_id["journal-remote"].source_kind == "runner_journal"
    assert by_id["journal-remote"].storage_uri == "rustfs://runner-bucket/journal/evidence.json"
    assert by_id["journal-remote"].status == "declared"
    assert "do-not-export" not in json.dumps([item.model_dump(mode="json") for item in references])


@pytest.mark.parametrize("filename,neighbor", [
    ("runner.sqlite3#审批", "runner.sqlite3"),
    ("runner%20journal.sqlite3", "runner journal.sqlite3"),
])
@pytest.mark.parametrize("kind", ["artifacts", "reconciliation"])
def test_runner_inventory_reads_exact_journal_filename(tmp_path, filename, neighbor, kind):
    from src.application.compatibility.runner_journal import RunnerJournal
    from src.runtime.framework_database_backup_inventory import (
        capture_runner_artifact_references, capture_runner_reconciliation_references,
    )

    target = tmp_path / filename
    for path, identity in ((target, "selected"), (tmp_path / neighbor, "neighbor")):
        journal = RunnerJournal(path, base_url="http://runner", runner_id=identity)
        try:
            journal.enqueue([{
                "task_id": identity + "-task", "assigned_runner_id": identity,
                "dispatch_id": "dispatch", "plan_id": "plan", "environment_id": "env",
                "metadata": {"assignment_id": identity + "-assignment"},
                "artifacts": [{"artifact_id": identity + "-evidence", "type": "runner_log",
                    "uri": f"rustfs://runner-bucket/{identity}/evidence.json",
                    "metadata": {"sha256": "a" * 64, "size_bytes": 17}}],
            }])
        finally:
            journal.close()
    before = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()}
    capture = capture_runner_artifact_references if kind == "artifacts" else capture_runner_reconciliation_references
    reference, = capture(journal_paths=(target,))
    assert reference.source_path == str(target.resolve())
    assert (reference.runner_id, reference.task_id) == ("selected", "selected-task")
    if kind == "artifacts":
        assert reference.artifact_id == "selected-evidence"
        assert reference.storage_uri == "rustfs://runner-bucket/selected/evidence.json"
    else:
        assert reference.assignment_id == "selected-assignment" and reference.status == "unknown"
    assert {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in tmp_path.iterdir()} == before


def test_runner_rustfs_reference_is_shared_with_object_projection():
    from types import SimpleNamespace
    from src.runtime.framework_consistent_backup import backup_external_object_uris, backup_object_references
    from src.runtime.framework_database_backup_inventory import FrameworkRunnerArtifactReference

    reference = FrameworkRunnerArtifactReference(
        source_kind="runner_journal", source_path="runner.sqlite3", runner_id="runner",
        task_id="task", artifact_id="runner-object", uri="rustfs://runner-bucket/evidence.json",
        storage_uri="rustfs://runner-bucket/evidence.json", status="declared",
        sha256="a" * 64, size_bytes=17)
    inventory = SimpleNamespace(
        model_evidence_objects=(), api_document_references=(), document_operation_references=(),
        generation_object_references=(), runner_artifact_references=(reference,), tool_artifact_references=())
    projected = backup_object_references(inventory)
    assert [(label, item.storage_uri, item.sha256, item.size_bytes) for label, item in projected] == [
        ("Runner artifact", "rustfs://runner-bucket/evidence.json", "a" * 64, 17)]
    assert backup_external_object_uris(inventory) == ("rustfs://runner-bucket/evidence.json",)


def test_runner_rustfs_reference_without_digest_cannot_be_projected_for_restore():
    from types import SimpleNamespace
    from src.runtime.framework_consistent_backup import backup_object_references
    from src.runtime.framework_database_backup_inventory import FrameworkRunnerArtifactReference

    reference = FrameworkRunnerArtifactReference(
        source_kind="server_state", source_path="runner_state.json", artifact_id="unknown",
        uri="rustfs://runner-bucket/unknown", storage_uri="rustfs://runner-bucket/unknown",
        status="declared")
    inventory = SimpleNamespace(
        model_evidence_objects=(), api_document_references=(), document_operation_references=(),
        generation_object_references=(), runner_artifact_references=(reference,), tool_artifact_references=())
    with pytest.raises(ValueError, match="restorable digest or size"):
        backup_object_references(inventory)


def test_resource_and_runner_retention_references_are_redacted():
    from src.runtime.framework_database_backup_inventory import (
        FrameworkResourceAllocationRetentionReference,
        FrameworkResourceCleanupRetentionReference,
        FrameworkResourceCleanupQueryRetentionReference,
        FrameworkRunnerReconciliationReference,
    )

    cleanup = FrameworkResourceCleanupRetentionReference(
        task_id="cleanup-task",
        resource_id="resource-1",
        resource_type="docker",
        allocation_id="allocation-1",
        status="failed",
        reconciliation_status="unknown",
        attempts=1,
        updated_at=datetime.now(timezone.utc),
    )
    allocation = FrameworkResourceAllocationRetentionReference(
        allocation_id="allocation-1",
        resource_id="resource-1",
        resource_type="docker",
        state="unbound",
        created_at=datetime.now(timezone.utc),
        bound_at=None,
    )
    query = FrameworkResourceCleanupQueryRetentionReference(
        query_id="query-1", task_id="cleanup-task", status="pending",
        requested_at=datetime.now(timezone.utc), recorded_at=None,
    )
    runner = FrameworkRunnerReconciliationReference(
        source_kind="runner_journal",
        source_path="runner.sqlite3",
        runner_id="runner-1",
        task_id="runner-task",
        assignment_id="assignment-1",
        journal_phase="executing",
        status="unknown",
        reason_code="journal_unacknowledged",
    )
    serialized = json.dumps([cleanup.model_dump(mode="json"), allocation.model_dump(mode="json"), query.model_dump(mode="json"), runner.model_dump(mode="json")])
    assert "lease_token" not in serialized
    assert "lease_record" not in serialized
    assert "command" not in serialized


def test_memory_retention_reference_excludes_vector_and_record_payload():
    from src.runtime.framework_database_backup_inventory import FrameworkMemoryRetentionReference

    reference = FrameworkMemoryRetentionReference(
        source_kind="vector_repair", operation_id="operation-1", entry_id="repair-1",
        memory_id="memory-1", status="unknown", requested_at=datetime.now(timezone.utc),
        recorded_at=None,
    )
    payload = reference.model_dump_json()
    assert '"vector"' not in payload and '"embedding"' not in payload
    assert '"record":' not in payload and '"content":' not in payload


@pytest.mark.asyncio
async def test_inventory_cli_rejects_blank_database_before_loading_connections(tmp_path, monkeypatch):
    from src.cli import framework_database_backup_inventory as cli

    monkeypatch.setattr(cli, 'get_settings', lambda: pytest.fail('Blank source must not reach connection settings'))
    with pytest.raises(ValueError, match='Explicit source database'):
        await cli.execute(SimpleNamespace(output=tmp_path/'blank.json', postgres_database='  '))
    assert list(tmp_path.iterdir()) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('variant',['archive_only','reference_only','same_path','occupied','container_only'])
async def test_paired_inventory_cli_rejects_invalid_outputs_before_loading_connections(tmp_path,monkeypatch,variant):
    from src.cli import framework_database_backup_inventory as cli

    output,archive,reference=(tmp_path/name for name in ('inventory.json','postgres.dump','reference.json'))
    if variant=='occupied':
        archive.write_bytes(b'original')
    args=SimpleNamespace(output=output,postgres_database='explicit',
        postgres_archive=None if variant in {'reference_only','container_only'} else archive,
        postgres_reference=None if variant in {'archive_only','container_only'} else output if variant=='same_path' else reference,
        postgres_docker_container='selected-existing-container' if variant=='container_only' else None)
    monkeypatch.setattr(cli,'get_settings',lambda:pytest.fail('Invalid pair must not reach connection settings'))
    with pytest.raises(FileExistsError if variant=='occupied' else ValueError):
        await cli.execute(args)
    assert not output.exists() and not reference.exists()
    if variant=='occupied':
        assert archive.read_bytes()==b'original'


@pytest.mark.asyncio
@pytest.mark.parametrize('variant',['closure_only','source_only','same_path','occupied'])
async def test_selected_closure_cli_rejects_invalid_contract_before_settings(tmp_path,monkeypatch,variant):
    from src.cli import framework_database_backup_inventory as cli

    closure=tmp_path/'closure.json'
    if variant=='occupied':
        closure.write_bytes(b'original-closure')
    args=SimpleNamespace(output=tmp_path/'inventory.json',postgres_database='explicit',
        postgres_archive=None if variant=='closure_only' else tmp_path/'postgres.dump',
        postgres_reference=None if variant=='closure_only' else tmp_path/'postgres-reference.json',
        postgres_docker_container=None,checkpoint_source=tmp_path/'source.json',
        checkpoint_config=None if variant=='source_only' else tmp_path/'config.json',
        closure_output=None if variant=='source_only' else tmp_path/'inventory.json' if variant=='same_path' else closure)
    monkeypatch.setattr(cli,'get_settings',lambda:pytest.fail('Invalid selection must precede Settings and connections'))
    with pytest.raises(FileExistsError if variant=='occupied' else ValueError):
        await cli.execute(args)
    assert not args.output.exists() and not (tmp_path/'postgres.dump').exists()
    if variant=='occupied':
        assert closure.read_bytes()==b'original-closure'


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_LIVE_RUSTFS_TESTS') != '1', reason='requires existing authorized RustFS')
async def test_database_inventory_cli_archives_and_restores_two_session_objects(inventory_harness, tmp_path):
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory, write_database_backup_inventory

    sample = inventory_harness
    h = sample.h
    settings = h.settings.model_copy(deep=True)
    settings.storage.rustfs_endpoint = os.getenv('QA_LIVE_RUSTFS_ENDPOINT', settings.storage.rustfs_endpoint)
    storage = ArtifactStorageService(settings)
    inventory_path, archive, reference = (tmp_path/name for name in ('inventory.json', 'objects.zip', 'reference.json'))
    facts = await capture_database_backup_inventory(settings)
    budgets_before = {binding.binding_id: (await h.calls.snapshot(binding)).model_dump(mode='json')
        for binding in (h.binding, sample.second)}
    write_database_backup_inventory(inventory_path, facts)
    original = inventory_path.read_bytes()
    env = {key:value for key,value in os.environ.items() if key.upper().split('__')[0] != 'STORAGE'}
    env['STORAGE'] = settings.storage.model_dump_json()

    async def cli(operation, *, label=None):
        args=[sys.executable,'-m','src.cli.framework_object_backup',operation,
            '--archive',str(archive),'--reference',str(reference)]
        if operation == 'dump-database-inventory':
            args += ['--inventory',str(inventory_path)]
        result=await asyncio.to_thread(subprocess.run,args,env=env,capture_output=True,
            cwd=Path(__file__).resolve().parents[1],timeout=60)
        label = label or operation
        (tmp_path/(label+'.stdout')).write_bytes(result.stdout)
        (tmp_path/(label+'.stderr')).write_bytes(result.stderr)
        assert result.returncode==0,(result.stdout,result.stderr)
        return json.loads(result.stdout)

    try:
        await asyncio.to_thread(storage._rustfs_client().head_bucket,Bucket=settings.storage.rustfs_bucket)
        for uri,content in sample.object_contents.items():
            assert uri.startswith(f'rustfs://{settings.storage.rustfs_bucket}/codex-database-inventory/')
            await storage.store_uploaded_bytes(content=content,filename='source.json',object_prefix='',
                object_name=uri.split('/',3)[3],content_type='application/json')
        assert (await cli('dump-database-inventory'))['object_count']==4
        assert inventory_path.read_bytes()==original
        for uri in sample.object_contents:
            await storage.delete_object_uri(uri)
        assert await cli('restore')=={'created':4,'existing':0}
        assert {uri:(await storage.read_object_uri(uri))['content'] for uri in sample.object_contents}==sample.object_contents
        assert await cli('restore',label='restore-existing')=={'created':0,'existing':4}
        assert budgets_before == {binding.binding_id: (await h.calls.snapshot(binding)).model_dump(mode='json')
            for binding in (h.binding, sample.second)}
    finally:
        for uri in sample.object_contents:
            await storage.delete_object_uri(uri)
        await storage.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('variant', ['same', 'changed', 'foreign'])
async def test_database_inventory_object_union_reuses_digest_and_dedup_contracts(tmp_path, variant):
    from src.runtime.framework_consistent_backup import FrameworkBackupArtifactReference, FrameworkBackupObjectReference
    from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory, backup_database_inventory_objects
    from src.schemas.framework_model_call import FrameworkModelObject

    uri='rustfs://owned/same.json' if variant != 'foreign' else 'rustfs://foreign/same.json'
    content=b'original'
    model=FrameworkModelObject(storage_uri=uri,sha256=hashlib.sha256(content).hexdigest(),size_bytes=len(content))
    facts=FrameworkDatabaseBackupInventory(source_database='explicit-test',checkpoint_schema='checkpoints',
        observed_at=datetime.now(timezone.utc),database_snapshot='1:1:',source_tables={},table_presence={},
        session_ids=('first','second'),runtime_bindings=(),artifact_sessions={'first':('artifact',)},checkpoint_scopes=(),
        model_evidence_objects=tuple(FrameworkBackupObjectReference(binding_id=binding,attempt_id='same-attempt',
            origin='call_request',reference=model) for binding in ('one','two')),
        tool_artifact_references=(FrameworkBackupArtifactReference(artifact_id='artifact',path='rustfs://owned/same.json',
            storage_mode='path_only'),))
    reads=[]

    class Storage:
        async def read_object_uri(self, target):
            reads.append(target)
            return {'content':content if variant != 'changed' else b'changed','content_type':'application/json'}

    archive=tmp_path/'union.zip'
    if variant == 'foreign':
        with pytest.raises(ValueError,match='configured backup bucket'):
            await backup_database_inventory_objects(Storage(),facts,archive,bucket_name='owned')
        assert not reads and not archive.exists()
    elif variant == 'changed':
        with pytest.raises(ValueError,match='Conflicting object references'):
            await backup_database_inventory_objects(Storage(),facts,archive,bucket_name='owned')
        assert not archive.exists()
    else:
        reference=await backup_database_inventory_objects(Storage(),facts,archive,bucket_name='owned')
        assert reference.object_count==1 and len(facts.model_evidence_objects)==2
    assert not list(tmp_path.glob('.framework-objects-*'))


@pytest.mark.asyncio
async def test_database_inventory_object_writer_consumes_api_document_assets_including_empty(tmp_path):
    from src.runtime.framework_database_backup_inventory import (
        FrameworkApiDocumentAssetReference, FrameworkDatabaseBackupInventory, FrameworkDocumentOperationObjectReference,
        FrameworkGenerationObjectReference,
        backup_database_inventory_objects,
    )

    content = b''
    uri = 'rustfs://owned/api-docs/empty'
    generation_uri = 'rustfs://owned/generation/response'
    facts = FrameworkDatabaseBackupInventory(source_database='explicit-test', checkpoint_schema='checkpoints',
        observed_at=datetime.now(timezone.utc), database_snapshot='1:1:', source_tables={}, table_presence={},
        session_ids=(), runtime_bindings=(), artifact_sessions={}, checkpoint_scopes=(), model_evidence_objects=(),
        tool_artifact_references=(), api_document_references=(FrameworkApiDocumentAssetReference(
            asset_id='asset-empty', document_id='document', version_id=None, kind='original', filename='empty.bin',
            content_type='application/octet-stream', storage_uri=uri, sha256=hashlib.sha256(content).hexdigest(),
        size_bytes=0, reason='test'),), document_operation_references=(FrameworkDocumentOperationObjectReference(
            operation='parse', source_kind='snapshot', source_id='snapshot', storage_uri='rustfs://owned/parse/result',
            sha256=hashlib.sha256(b'parse').hexdigest(), size_bytes=5),), generation_object_references=(
            FrameworkGenerationObjectReference(source_kind='task_response', source_id='task', storage_uri=generation_uri,
                sha256=hashlib.sha256(b'generation').hexdigest(), size_bytes=10),))

    class Storage:
        async def read_object_uri(self, target):
            assert target in {uri, 'rustfs://owned/parse/result', generation_uri}
            raw = content if target == uri else b'parse' if target.endswith('/parse/result') else b'generation'
            return {'content': raw, 'content_type': 'application/octet-stream'}

    reference = await backup_database_inventory_objects(Storage(), facts, tmp_path / 'api.zip', bucket_name='owned')
    assert reference.schema_version == 2 and reference.object_count == 3


@pytest.mark.asyncio
async def test_database_inventory_requires_explicit_allowlist_for_multiple_buckets(tmp_path):
    from src.runtime.framework_database_backup_inventory import (
        FrameworkApiDocumentAssetReference, FrameworkDatabaseBackupInventory,
        backup_database_inventory_objects,
    )
    main_uri, safe_uri = 'rustfs://owned/main/object', 'rustfs://upload-safe/api/document'
    main_raw, safe_raw = b'main', b'api-document'
    facts = FrameworkDatabaseBackupInventory(source_database='explicit-test', checkpoint_schema='checkpoints',
        observed_at=datetime.now(timezone.utc), database_snapshot='1:1:', source_tables={}, table_presence={},
        session_ids=(), runtime_bindings=(), artifact_sessions={}, checkpoint_scopes=(), model_evidence_objects=(),
        tool_artifact_references=(), api_document_references=(FrameworkApiDocumentAssetReference(
            asset_id='api-safe', document_id='document', version_id=None, kind='original', filename='document.json',
            content_type='application/json', storage_uri=safe_uri, sha256=hashlib.sha256(safe_raw).hexdigest(),
            size_bytes=len(safe_raw), reason='test'),))

    class Storage:
        async def read_object_uri(self, uri):
            return {'content': {main_uri: main_raw, safe_uri: safe_raw}[uri], 'content_type': 'application/json'}

    with pytest.raises(ValueError, match='configured backup bucket'):
        await backup_database_inventory_objects(Storage(), facts, tmp_path / 'single.zip', bucket_name='owned')
    assert not (tmp_path / 'single.zip').exists()
    reference = await backup_database_inventory_objects(Storage(), facts, tmp_path / 'multi.zip',
        bucket_names=('owned', 'upload-safe'))
    assert reference.object_count == 1


@pytest.mark.asyncio
async def test_application_capture_does_not_claim_missing_approval_table(inventory_harness):
    from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory

    settings = inventory_harness.h.settings.model_copy(deep=True)
    settings.database.postgres_approval_table = "missing_approval_" + uuid4().hex[:12]
    facts = await capture_database_backup_inventory(settings)
    assert facts.schema_version == 5
    assert not facts.approval_activity_captured and facts.approval_application_captured is False
    assert facts.approval_references == ()
    assert facts.table_presence["approval"] is False
