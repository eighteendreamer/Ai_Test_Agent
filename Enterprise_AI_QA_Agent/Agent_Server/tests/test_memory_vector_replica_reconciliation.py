"""Inspect historical replica receipts without dispatching any external effect."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from types import SimpleNamespace

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.schemas.memory import MemoryWriteRequest
from src.schemas.framework_approval import approval_value_hash
from src.schemas.memory_vector_replica import memory_vector_replica_operation_id
from tests.test_memory_embedding_backfill_receipts import memory_backfill, maintenance_environment
from tests.test_memory_vector_replica import replica_transaction


def originals(h):
    result = {}
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        for table in (h.settings.database.postgres_memory_table, h.store._vector_replica_operations.table,
            h.store._embedding_operations.table, h.store._page_projections.table):
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            if cur.fetchone()["relation"] is None:
                result[table] = None
            else:
                cur.execute(f"SELECT to_jsonb(r) AS record FROM {table} r ORDER BY 1")
                result[table] = cur.fetchall()
    return result


async def prepared(h, *, verified=True):
    point = await h.store.write(MemoryWriteRequest(content="private-replica-source", metadata={
        "embedding": [1., 0.], "embedding_version": "fixture-v1", "environment": "qa",
    }))
    source = await h.store.get_vector_record(point.id)
    target = h.redis.memory_replica_target(source)
    operation_id = memory_vector_replica_operation_id(source, target)
    if verified:
        await h.service._repair_vector_replica(point.id)
    else:
        await h.store.record_vector_replica_observation(source, target, verified=False)
    return source, target, operation_id


@pytest.mark.asyncio
async def test_replica_diagnosis_missing_journal_does_not_create_it(memory_backfill):
    h = memory_backfill
    before = originals(h)

    report = await h.store.reconcile_vector_replica("not-recorded")

    assert report.status == "not_recorded" and report.reason_code == "receipt_store_missing"
    assert report.receipt_store_present is False and report.source_store_present is True
    assert report.historical_verified is False and report.target_checked is False
    assert report.target_status == "not_checked" and report.automatic_replay_allowed is False
    assert report.observed_at.tzinfo is not None and report.snapshot_id
    assert originals(h) == before


@pytest.mark.asyncio
async def test_replica_diagnosis_without_either_store_does_not_initialize_them(memory_backfill):
    settings = memory_backfill.settings.model_copy(deep=True)
    settings.database.postgres_memory_table += "_missing"
    h = SimpleNamespace(settings=settings, store=PostgresVectorMemoryStore(settings))
    before = originals(h)

    report = await h.store.reconcile_vector_replica("not-recorded")

    assert report.status == "not_recorded" and report.reason_code == "receipt_store_missing"
    assert report.receipt_store_present is False and report.source_store_present is False
    assert report.automatic_replay_allowed is False and originals(h) == before


@pytest.mark.asyncio
async def test_replica_diagnosis_existing_journal_does_not_infer_an_unrecorded_operation(replica_transaction):
    h = replica_transaction
    await prepared(h)
    before = originals(h)

    report = await h.store.reconcile_vector_replica("different-operation")

    assert report.status == "not_recorded" and report.reason_code == "receipt_not_recorded"
    assert report.receipt_store_present is True and report.receipt_recorded is False
    assert report.memory_id is None and report.target_checked is False
    assert report.automatic_replay_allowed is False and originals(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("phase,expected,reason", [
    ("intent", "unknown", "intent_unconfirmed"),
    ("verified", "receipt_verified", "receipt_source_verified"),
    ("revision", "drifted", "source_changed"),
    ("metadata", "drifted", "source_proof_mismatch"),
    ("vector", "drifted", "source_proof_mismatch"),
    ("missing_row", "drifted", "source_missing"),
    ("unembedded", "drifted", "source_unembedded"),
    ("missing_store", "drifted", "source_store_missing"),
])
async def test_replica_diagnosis_separates_historical_confirmation_from_current_source(
    replica_transaction, phase, expected, reason,
):
    h = replica_transaction
    source, target, operation_id = await prepared(h, verified=phase != "intent")
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        table = h.settings.database.postgres_memory_table
        if phase == "revision":
            cur.execute(f"UPDATE {table} SET updated_at=updated_at+interval '1 second' WHERE id=%s", (source.id,))
        elif phase == "metadata":
            cur.execute(f"UPDATE {table} SET metadata=jsonb_set(metadata,'{{environment}}','\"changed\"'::jsonb) WHERE id=%s", (source.id,))
        elif phase == "vector":
            cur.execute(f"UPDATE {table} SET embedding='[0,1]' WHERE id=%s", (source.id,))
        elif phase == "missing_row":
            cur.execute(f"DELETE FROM {table} WHERE id=%s", (source.id,))
        elif phase == "unembedded":
            cur.execute(f"UPDATE {table} SET embedding=NULL WHERE id=%s", (source.id,))
        elif phase == "missing_store":
            cur.execute(f"DROP TABLE {table}")
    before = originals(h)

    report = await PostgresVectorMemoryStore(h.settings).reconcile_vector_replica(operation_id)

    assert report.status == expected and report.reason_code == reason
    assert report.receipt_status == ("intent_recorded" if phase == "intent" else "verified")
    assert report.historical_verified is (phase != "intent")
    assert report.source_matches is (phase in {"intent", "verified"})
    assert report.replica_operation_id == operation_id and report.memory_id == source.id
    assert report.target_checked is False and report.target_status == "not_checked"
    assert report.automatic_replay_allowed is False
    assert originals(h) == before


async def cli(h, operation_id):
    env = maintenance_environment(h)
    env["DATABASE__REDIS_URL"] = "redis://127.0.0.1:1/0"
    return await asyncio.to_thread(subprocess.run,
        [sys.executable, "-m", "src.cli.reconcile_memory_vector_replica", "--operation-id", operation_id],
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)


@pytest.mark.asyncio
async def test_replica_cli_reads_history_even_when_current_redis_target_is_missing(replica_transaction):
    h = replica_transaction
    source, target, operation_id = await prepared(h)
    await h.redis._client.delete(target.redis_key)
    before = originals(h)

    process = await cli(h, operation_id)

    assert process.returncode == 0, (process.stdout, process.stderr)
    report = json.loads(process.stdout)
    assert report["status"] == "receipt_verified" and report["historical_verified"] is True
    assert report["target_checked"] is False and report["target_status"] == "not_checked"
    assert report["source_matches"] is True and report["automatic_replay_allowed"] is False
    assert "private-replica-source" not in process.stdout + process.stderr
    assert "vector_sha256" not in process.stdout and "redis_key" not in process.stdout
    assert not await h.redis._client.exists(target.redis_key) and originals(h) == before


@pytest.mark.asyncio
async def test_replica_diagnosis_uses_one_read_only_snapshot_during_source_change(replica_transaction, monkeypatch):
    h = replica_transaction
    source, _target, operation_id = await prepared(h)
    read = h.store._vector_replica_operations.read

    def original_then_drift(cur, identity, **kwargs):
        receipt = read(cur, identity, **kwargs)
        cur.execute("SHOW transaction_read_only")
        assert cur.fetchone()["transaction_read_only"] == "on"
        cur.execute("SHOW transaction_isolation")
        assert cur.fetchone()["transaction_isolation"] == "repeatable read"
        with postgres_connect(h.settings) as conn, conn.cursor() as writer:
            writer.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET metadata="
                "jsonb_set(metadata,'{environment}','\"concurrent\"'::jsonb) WHERE id=%s", (source.id,))
        return receipt

    with monkeypatch.context() as race:
        race.setattr(h.store._vector_replica_operations, "read", original_then_drift)
        observed = await h.store.reconcile_vector_replica(operation_id)
    assert observed.status == "receipt_verified" and observed.source_matches is True
    before = originals(h)
    next_observed = await h.store.reconcile_vector_replica(operation_id)
    assert next_observed.status == "drifted" and next_observed.reason_code == "source_proof_mismatch"
    assert originals(h) == before


@pytest.mark.asyncio
async def test_replica_invalid_receipt_is_rejected_without_private_cli_traceback(replica_transaction):
    h = replica_transaction
    _source, _target, operation_id = await prepared(h)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.store._vector_replica_operations.table} SET record="
            "jsonb_set(record,'{target,redis_key}','\"private-invalid-target\"'::jsonb) WHERE replica_operation_id=%s",
            (operation_id,))
    before = originals(h)
    with pytest.raises(ValueError):
        await h.store.reconcile_vector_replica(operation_id)
    process = await cli(h, operation_id)
    assert process.returncode == 1 and "memory_vector_replica_reconciliation_failed" in process.stderr
    assert not process.stdout and "private-" not in process.stderr and "Traceback" not in process.stderr
    assert originals(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("digest_field", ["vector_sha256", "metadata_sha256"])
async def test_replica_diagnosis_does_not_promote_a_rehashed_foreign_content_proof(replica_transaction, digest_field):
    h = replica_transaction
    _source, _target, operation_id = await prepared(h)
    receipt = await h.store.get_vector_replica_receipt(operation_id)
    record = receipt.model_dump(mode="json")
    record["target"][digest_field] = "0" * 64
    intent = {key:value for key,value in record.items()
        if key not in {"replica_operation_id", "status", "intent_at", "verified_at"}}
    changed_id = approval_value_hash(intent)
    record["replica_operation_id"] = changed_id
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.store._vector_replica_operations.table} SET replica_operation_id=%s,record=%s::jsonb "
            "WHERE replica_operation_id=%s", (changed_id, json.dumps(record), operation_id))
    before = originals(h)

    report = await h.store.reconcile_vector_replica(changed_id)

    assert report.status == "drifted" and report.reason_code == "target_proof_mismatch"
    assert report.source_matches is True and report.historical_verified is True
    assert report.target_checked is False and report.automatic_replay_allowed is False
    assert originals(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("column", ["memory_id", "source_updated_at", "redis_sha256"])
async def test_replica_diagnosis_rejects_drift_between_index_and_receipt(replica_transaction, column):
    h = replica_transaction
    _source, _target, operation_id = await prepared(h)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        assignment = {"memory_id": "memory_id='foreign-memory'",
            "source_updated_at": "source_updated_at=source_updated_at+interval '1 second'",
            "redis_sha256": "redis_sha256=repeat('0',64)"}[column]
        cur.execute(f"UPDATE {h.store._vector_replica_operations.table} SET {assignment} WHERE replica_operation_id=%s",
            (operation_id,))
    before = originals(h)

    with pytest.raises(ValueError, match="index differs"):
        await h.store.reconcile_vector_replica(operation_id)

    assert originals(h) == before
