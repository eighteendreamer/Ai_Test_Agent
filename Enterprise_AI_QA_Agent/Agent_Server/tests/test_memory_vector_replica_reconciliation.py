"""Inspect historical replica receipts without dispatching any external effect."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from datetime import timedelta
from types import SimpleNamespace

import pytest
import pytest_asyncio

from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_identifiers import derived_postgres_table
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.infrastructure.redis_vector_store import RedisVectorStore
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


async def prepared(h, *, verified=True, version="fixture-v1"):
    point = await h.store.write(MemoryWriteRequest(content="private-replica-source", metadata={
        "embedding": [1., 0.], "embedding_version": version, "environment": "qa",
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


async def cli(h, operation_id, *, check_target=False, execute=False, record_query=None, read_query=None,
    record_repair=None, read_repair=None, redis_url=None):
    env = maintenance_environment(h)
    env["DATABASE__REDIS_URL"] = h.settings.database.redis_url if check_target or execute or record_query or record_repair else "redis://127.0.0.1:1/0"
    if redis_url is not None:
        env["DATABASE__REDIS_URL"] = redis_url
    command = [sys.executable, "-m", "src.cli.reconcile_memory_vector_replica", "--operation-id", operation_id]
    if check_target:
        command.append("--check-target")
    if execute:
        command.append("--execute")
    if record_query:
        command.extend(["--record-target-query", record_query])
    if read_query:
        command.extend(["--read-target-query", read_query])
    if record_repair:
        command.extend(["--record-repair", record_repair])
    if read_repair:
        command.extend(["--read-repair", read_repair])
    return await asyncio.to_thread(subprocess.run,
        command,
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


@pytest_asyncio.fixture
async def replica_target(memory_backfill):
    import os

    if os.getenv("RUN_LIVE_REDIS_TESTS") != "1":
        pytest.skip("requires real Redis")
    h = memory_backfill
    h.version = "replica_" + h.settings.database.postgres_memory_table.removeprefix("backfill_receipt_")
    h.redis = RedisVectorStore(h.settings.database.redis_url)
    from src.application.context.memory_runtime_service import MemoryRuntimeService

    h.service = MemoryRuntimeService(h.store, vector_store=h.redis)
    index = h.redis.index_name("memory", h.version)
    owned = False
    try:
        await h.redis.connect()
        assert index.encode() not in await h.redis._client.execute_command("FT._LIST")
        await h.redis.create_index(entity="memory", embedding_version=h.version, dimension=2)
        owned = True
        yield h
    finally:
        if owned and index.encode() in await h.redis._client.execute_command("FT._LIST"):
            await h.redis._client.execute_command("FT.DROPINDEX", index, "DD")
        await h.redis.close()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {h.store._vector_replica_operations.table}")
            cur.execute(f"DROP TABLE IF EXISTS {derived_postgres_table(h.settings.database.postgres_memory_table, 'vec_queries')}")
            cur.execute(f"DROP TABLE IF EXISTS {derived_postgres_table(h.settings.database.postgres_memory_table, 'vec_repairs')}")


@pytest.mark.asyncio
async def test_replica_cli_checks_exact_current_target_without_modifying_any_original(replica_target):
    h = replica_target
    _source, target, operation_id = await prepared(h, version=h.version)
    before = originals(h)
    redis_before = await h.redis._client.hgetall(target.redis_key)

    process = await cli(h, operation_id, check_target=True)

    assert process.returncode == 0, (process.stdout, process.stderr)
    report = json.loads(process.stdout)
    assert report["target_checked"] is True and report["target_status"] == "matching"
    assert report["source"]["historical_verified"] is True
    assert report["automatic_replay_allowed"] is False
    assert "private-" not in process.stdout + process.stderr and "redis_key" not in process.stdout
    assert originals(h) == before and await h.redis._client.hgetall(target.redis_key) == redis_before


@pytest.mark.asyncio
async def test_replica_target_observation_does_not_upgrade_an_unconfirmed_intent(replica_target):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    await h.redis.upsert(entity="memory", embedding_version=h.version, point_id=source.id,
        vector=source.embedding, metadata={"project_id": "", "case_version_id": "", "status": "active", "environment": "qa"},
        source_updated_at=source.updated_at)
    before = originals(h)

    report = await MemoryVectorReplicaDiagnostics(h.store, h.redis).inspect(operation_id)

    assert report.target_checked is True and report.target_status == "matching"
    assert report.source.status == "unknown" and report.source.historical_verified is False
    assert report.automatic_replay_allowed is False and originals(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["missing_key", "missing_index", "vector", "metadata", "revision"])
async def test_current_target_mismatch_never_repairs_or_erases_historical_confirmation(replica_target, fault):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, target, operation_id = await prepared(h, version=h.version)
    if fault == "missing_key":
        await h.redis._client.delete(target.redis_key)
    elif fault == "missing_index":
        await h.redis._client.execute_command("FT.DROPINDEX", target.index_name)
    else:
        fields = {"vector": {"embedding": h.redis.pack_vector([0., 1.])},
            "metadata": {"environment": "wrong"}, "revision": {"_source_updated_at": "future-revision"}}
        await h.redis._client.hset(target.redis_key, mapping=fields[fault])
    before = originals(h)
    raw = await h.redis._client.hgetall(target.redis_key)
    try:
        report = await MemoryVectorReplicaDiagnostics(h.store, h.redis).inspect(operation_id)

        assert report.target_checked is True and report.target_status == "not_matching"
        assert report.reason_code == "target_not_matching"
        assert report.source.historical_verified is True and report.source.status == "receipt_verified"
        assert report.source_recheck.source_matches is True and report.automatic_replay_allowed is False
        assert originals(h) == before and await h.redis._client.hgetall(target.redis_key) == raw
    finally:
        if fault == "missing_index":
            await h.redis._client.delete(target.redis_key)


@pytest.mark.asyncio
async def test_target_identity_mismatch_is_detected_before_any_redis_request(replica_target, monkeypatch):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, _target, operation_id = await prepared(h, version=h.version)
    before = originals(h)
    wrong = RedisVectorStore("redis://127.0.0.1:1/0")

    async def forbidden(**_kwargs):
        raise AssertionError("different target must be rejected before Redis I/O")

    monkeypatch.setattr(wrong, "matches_replica", forbidden)
    try:
        report = await MemoryVectorReplicaDiagnostics(h.store, wrong).inspect(operation_id)
        assert report.target_checked is False and report.target_status == "identity_mismatch"
        assert report.reason_code == "target_identity_mismatch" and originals(h) == before
    finally:
        await wrong.close()


@pytest.mark.asyncio
async def test_target_with_original_unreachable_endpoint_reports_unknown_without_replay(replica_target):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    source, _target, _operation_id = await prepared(h, verified=False, version=h.version)
    unreachable = RedisVectorStore("redis://127.0.0.1:1/0", socket_timeout_seconds=0.5)
    try:
        target = unreachable.memory_replica_target(source)
        receipt = await h.store.record_vector_replica_observation(source, target, verified=False)
        before = originals(h)
        report = await MemoryVectorReplicaDiagnostics(h.store, unreachable).inspect(receipt.replica_operation_id)
        assert report.target_checked is False and report.target_status == "unavailable"
        assert report.reason_code == "target_read_failed" and report.error_type in {"ConnectionError", "TimeoutError"}
        assert report.source.status == "unknown" and report.automatic_replay_allowed is False
        assert originals(h) == before
    finally:
        await unreachable.close()


@pytest.mark.asyncio
async def test_incompatible_target_index_is_reported_without_rebuilding_it(replica_target):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, target, operation_id = await prepared(h, version=h.version)
    await h.redis._client.execute_command("FT.DROPINDEX", target.index_name, "DD")
    await h.redis.create_index(entity="memory", embedding_version=h.version, dimension=3)
    before = originals(h)
    report = await MemoryVectorReplicaDiagnostics(h.store, h.redis).inspect(operation_id)
    assert report.target_checked is False and report.target_status == "incompatible"
    assert report.reason_code == "target_contract_mismatch" and report.error_type == "ValueError"
    assert report.source.historical_verified is True and originals(h) == before
    await h.redis.validate_index(entity="memory", embedding_version=h.version, dimension=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["source", "receipt", "target"])
async def test_target_read_race_does_not_report_a_stable_matching_observation(replica_target, monkeypatch, fault):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, target, operation_id = await prepared(h, version=h.version)
    matcher = h.redis.matches_replica
    before = originals(h)
    mutation = {}
    original_receipt = await h.store.get_vector_replica_receipt(operation_id)

    async def matching_then_change(**kwargs):
        matching = await matcher(**kwargs)
        if fault == "target":
            prefix = h.redis.prefix
            monkeypatch.setattr(h.redis, "prefix", lambda entity, version: prefix(entity, version) + "changed:")
        else:
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                if fault == "source":
                    cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET metadata="
                        "jsonb_set(metadata,'{environment}','\"racing-change\"'::jsonb) WHERE id=%s", (_source.id,))
                else:
                    changed_receipt = original_receipt.model_copy(update={
                        "intent_at": original_receipt.intent_at + timedelta(seconds=1),
                    })
                    cur.execute(f"UPDATE {h.store._vector_replica_operations.table} SET record="
                        "%s::jsonb WHERE replica_operation_id=%s", (changed_receipt.model_dump_json(), operation_id))
            mutation.update(originals(h))
        return matching

    monkeypatch.setattr(h.redis, "matches_replica", matching_then_change)
    report = await MemoryVectorReplicaDiagnostics(h.store, h.redis).inspect(operation_id)
    assert report.target_checked is True and report.automatic_replay_allowed is False
    if fault == "target":
        assert report.target_status == "identity_mismatch" and report.reason_code == "target_identity_changed"
        assert originals(h) == before
    else:
        assert report.target_status == "unknown" and report.reason_code == "source_or_receipt_changed"
        assert originals(h) == mutation
    assert await h.redis._client.exists(target.redis_key)


@pytest.mark.asyncio
async def test_target_check_with_drifted_source_never_contacts_redis(replica_target, monkeypatch):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    source, _target, operation_id = await prepared(h, version=h.version)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET stale=TRUE WHERE id=%s", (source.id,))

    def forbidden(_source):
        raise AssertionError("drifted source must not grant target read authority")

    monkeypatch.setattr(h.redis, "memory_replica_target", forbidden)
    before = originals(h)
    report = await MemoryVectorReplicaDiagnostics(h.store, h.redis).inspect(operation_id)
    assert report.target_checked is False and report.target_status == "not_checked"
    assert report.source.status == "drifted" and originals(h) == before


@pytest.mark.asyncio
async def test_target_programming_error_is_not_swallowed_as_unavailability(replica_target, monkeypatch):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, _target, operation_id = await prepared(h, version=h.version)

    async def broken(**_kwargs):
        raise RuntimeError("private-programming-failure")

    monkeypatch.setattr(h.redis, "matches_replica", broken)
    before = originals(h)
    with pytest.raises(RuntimeError, match="private-programming-failure"):
        await MemoryVectorReplicaDiagnostics(h.store, h.redis).inspect(operation_id)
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


@pytest.mark.asyncio
async def test_replica_execute_cli_repairs_only_the_original_missing_target(replica_target):
    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version)
    await h.redis._client.delete(target.redis_key)
    before = originals(h)
    active = await h.redis._client.get(h.redis.active_key("memory"))

    process = await cli(h, operation_id, execute=True)

    assert process.returncode == 0, (process.stdout, process.stderr)
    result = json.loads(process.stdout)
    assert result["scope"] == "memory_vector_replica_only"
    assert result["replica_operation_id"] == operation_id and result["memory_id"] == source.id
    assert result["redis_write_attempted"] is True and result["receipt_status"] == "verified"
    assert result["automatic_replay_allowed"] is False
    assert "private-" not in process.stdout + process.stderr and "redis_key" not in process.stdout
    assert await h.redis.matches_replica(entity="memory", embedding_version=h.version, point_id=source.id,
        vector=source.embedding, metadata={"project_id": "", "case_version_id": "", "status": "active", "environment": "qa"},
        source_updated_at=source.updated_at)
    assert originals(h) == before and await h.redis._client.get(h.redis.active_key("memory")) == active
    replay = await cli(h, operation_id, execute=True)
    assert replay.returncode == 0, (replay.stdout, replay.stderr)
    assert json.loads(replay.stdout)["redis_write_attempted"] is False and originals(h) == before


@pytest.mark.asyncio
async def test_replica_execute_confirms_the_same_intent_when_target_already_matches(replica_target):
    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    original = await h.store.get_vector_replica_receipt(operation_id)
    await h.redis.upsert(entity="memory", embedding_version=h.version, point_id=source.id,
        vector=source.embedding, metadata={"project_id": "", "case_version_id": "", "status": "active", "environment": "qa"},
        source_updated_at=source.updated_at)
    redis_before = await h.redis._client.hgetall(target.redis_key)

    result = await h.service.repair_vector_replica(operation_id)

    assert result.replica_operation_id == operation_id and result.redis_write_attempted is False
    confirmed = await h.store.get_vector_replica_receipt(operation_id)
    assert confirmed.original_intent() == original.original_intent() and confirmed.intent_at == original.intent_at
    assert confirmed.status == "verified" and confirmed.verified_at is not None
    assert await h.store.get_vector_record(source.id) == source
    assert await h.redis._client.hgetall(target.redis_key) == redis_before
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS total FROM {h.store._vector_replica_operations.table}")
        assert cur.fetchone()["total"] == 1


@pytest.mark.asyncio
async def test_replica_execute_without_a_journal_never_initializes_or_contacts_redis(memory_backfill):
    from src.application.context.memory_runtime_service import MemoryRuntimeService

    h = memory_backfill
    vector = RedisVectorStore("redis://127.0.0.1:1/0")
    before = originals(h)
    try:
        with pytest.raises(ValueError, match="receipt_store_missing"):
            await MemoryRuntimeService(h.store, vector_store=vector).repair_vector_replica("unknown")
        assert vector._client is None and originals(h) == before
    finally:
        await vector.close()


def drift_repair_original(h, source, receipt, fault):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        table = h.store._vector_replica_operations.table
        if fault == "receipt_missing":
            cur.execute(f"DELETE FROM {table} WHERE replica_operation_id=%s", (receipt.replica_operation_id,))
        elif fault == "receipt_store_missing":
            cur.execute(f"DROP TABLE {table}")
        elif fault == "receipt_changed":
            changed = receipt.model_copy(update={"intent_at": receipt.intent_at + timedelta(seconds=1)})
            cur.execute(f"UPDATE {table} SET record=%s::jsonb WHERE replica_operation_id=%s",
                (changed.model_dump_json(), receipt.replica_operation_id))
        elif fault == "source_revision":
            cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} "
                "SET updated_at=updated_at+interval '1 second' WHERE id=%s", (source.id,))
        elif fault == "source_metadata":
            cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} "
                "SET metadata=jsonb_set(metadata,'{environment}','\"drifted\"'::jsonb) WHERE id=%s", (source.id,))
        elif fault == "source_vector":
            cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET embedding='[0,1]' WHERE id=%s", (source.id,))
        elif fault == "source_unembedded":
            cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET embedding=NULL WHERE id=%s", (source.id,))
        else:
            raise AssertionError(f"unrecognized fixture mutation {fault}")


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["receipt_missing", "source_revision", "source_metadata", "source_vector", "source_unembedded"])
async def test_replica_execute_rejects_unproven_originals_before_redis_io(replica_target, monkeypatch, fault):
    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    receipt = await h.store.get_vector_replica_receipt(operation_id)
    drift_repair_original(h, source, receipt, fault)
    before = originals(h)

    async def forbidden_io(*_args, **_kwargs):
        raise AssertionError("an unproven source must not contact Redis")

    with monkeypatch.context() as guard:
        guard.setattr(h.redis._client, "execute_command", forbidden_io)
        with pytest.raises(ValueError, match="source is not verified"):
            await h.service.repair_vector_replica(operation_id)
    assert originals(h) == before and not await h.redis._client.exists(target.redis_key)


@pytest.mark.asyncio
async def test_replica_execute_rejects_a_different_endpoint_before_connecting(replica_target):
    from src.application.context.memory_runtime_service import MemoryRuntimeService

    h = replica_target
    _source, target, operation_id = await prepared(h, verified=False, version=h.version)
    other = RedisVectorStore("redis://127.0.0.1:1/0", socket_timeout_seconds=0.5)
    before = originals(h)
    try:
        with pytest.raises(ValueError, match="original identity"):
            await MemoryRuntimeService(h.store, vector_store=other).repair_vector_replica(operation_id)
        assert not other._client.connection_pool._in_use_connections
        assert not other._client.connection_pool._available_connections
        assert originals(h) == before and not await h.redis._client.exists(target.redis_key)
    finally:
        await other.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["snapshot", "target_read"])
@pytest.mark.parametrize("fault", ["receipt_missing", "receipt_store_missing", "receipt_changed", "source_metadata", "target"])
async def test_replica_execute_rechecks_originals_before_any_write(replica_target, monkeypatch, boundary, fault):
    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    receipt = await h.store.get_vector_replica_receipt(operation_id)
    load, match = h.store.load_vector_replica_diagnostic, h.redis.matches_replica
    mutation = {}

    def drift():
        if fault == "target":
            prefix = h.redis.prefix
            monkeypatch.setattr(h.redis, "prefix", lambda entity, version: prefix(entity, version) + "changed:")
        else:
            drift_repair_original(h, source, receipt, fault)
        mutation.update(originals(h))

    async def snapshot_then_drift(identity):
        result = await load(identity)
        drift()
        return result

    async def target_then_drift(**kwargs):
        result = await match(**kwargs)
        assert result is False
        drift()
        return result

    if boundary == "snapshot":
        monkeypatch.setattr(h.store, "load_vector_replica_diagnostic", snapshot_then_drift)
    else:
        monkeypatch.setattr(h.redis, "matches_replica", target_then_drift)
    with pytest.raises((ValueError, RuntimeError)):
        await h.service.repair_vector_replica(operation_id)
    assert originals(h) == mutation and not await h.redis._client.exists(target.redis_key)
    assert not await h.redis._client.exists(target.redis_key.replace(source.id, "changed:" + source.id))


@pytest.mark.asyncio
async def test_replica_execute_lost_redis_ack_recovers_by_reading_same_intent_in_a_new_process(replica_target, monkeypatch):
    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    original = await h.store.get_vector_replica_receipt(operation_id)
    upsert = h.redis.upsert
    calls = []

    async def committed_but_ack_lost(**kwargs):
        calls.append(kwargs)
        await upsert(**kwargs)
        raise ConnectionError("private-redis-ack-lost")

    monkeypatch.setattr(h.redis, "upsert", committed_but_ack_lost)
    with pytest.raises(ConnectionError, match="ack-lost"):
        await h.service.repair_vector_replica(operation_id)
    assert await h.store.get_vector_replica_receipt(operation_id) == original
    committed = await h.redis._client.hgetall(target.redis_key)
    assert committed[b"embedding"] == h.redis.pack_vector(source.embedding) and len(calls) == 1

    process = await cli(h, operation_id, execute=True)

    assert process.returncode == 0, (process.stdout, process.stderr)
    assert json.loads(process.stdout)["redis_write_attempted"] is False
    confirmed = await h.store.get_vector_replica_receipt(operation_id)
    assert confirmed.original_intent() == original.original_intent() and confirmed.intent_at == original.intent_at
    assert confirmed.status == "verified" and await h.store.get_vector_record(source.id) == source
    assert await h.redis._client.hgetall(target.redis_key) == committed


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["receipt_missing", "receipt_changed", "source_metadata", "target"])
async def test_replica_execute_never_confirms_changed_originals_after_real_upsert(replica_target, monkeypatch, fault):
    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    receipt = await h.store.get_vector_replica_receipt(operation_id)
    upsert = h.redis.upsert
    mutation = {}

    async def write_then_drift(**kwargs):
        result = await upsert(**kwargs)
        if fault == "target":
            prefix = h.redis.prefix
            monkeypatch.setattr(h.redis, "prefix", lambda entity, version: prefix(entity, version) + "changed:")
        else:
            drift_repair_original(h, source, receipt, fault)
        mutation.update(originals(h))
        return result

    monkeypatch.setattr(h.redis, "upsert", write_then_drift)
    with pytest.raises(RuntimeError):
        await h.service.repair_vector_replica(operation_id)
    assert originals(h) == mutation
    committed = await h.redis._client.hgetall(target.redis_key)
    assert committed[b"embedding"] == h.redis.pack_vector(source.embedding)
    assert not await h.redis._client.exists(target.redis_key.replace(source.id, "changed:" + source.id))


@pytest.mark.asyncio
async def test_replica_execute_cannot_overwrite_a_newer_redis_revision(replica_target):
    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    await h.redis.upsert(entity="memory", embedding_version=h.version, point_id=source.id,
        vector=[0., 1.], metadata={"environment": "newer"}, source_updated_at=source.updated_at + timedelta(seconds=1))
    before, redis_before = originals(h), await h.redis._client.hgetall(target.redis_key)

    with pytest.raises(RuntimeError, match="does not match"):
        await h.service.repair_vector_replica(operation_id)

    assert originals(h) == before and await h.redis._client.hgetall(target.redis_key) == redis_before


@pytest.mark.asyncio
async def test_replica_execute_does_not_rebuild_an_incompatible_index(replica_target):
    h = replica_target
    _source, target, operation_id = await prepared(h, verified=False, version=h.version)
    await h.redis._client.execute_command("FT.DROPINDEX", target.index_name, "DD")
    await h.redis.create_index(entity="memory", embedding_version=h.version, dimension=3)
    before = originals(h)

    with pytest.raises(ValueError, match="contract does not match"):
        await h.service.repair_vector_replica(operation_id)

    assert originals(h) == before and not await h.redis._client.exists(target.redis_key)
    await h.redis.validate_index(entity="memory", embedding_version=h.version, dimension=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_replica_execute_propagates_program_errors_and_cancellation(replica_target, monkeypatch, caplog, error):
    h = replica_target
    _source, target, operation_id = await prepared(h, verified=False, version=h.version)
    before = originals(h)

    async def failed_read(**kwargs):
        raise error("private-program-failure")

    monkeypatch.setattr(h.redis, "matches_replica", failed_read)
    with pytest.raises(error):
        await h.service.repair_vector_replica(operation_id)
    assert originals(h) == before and not await h.redis._client.exists(target.redis_key)
    assert "memory_vector_replica_repair_rejected" in caplog.text and "private-program-failure" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["redis_committed", "receipt_committed"])
async def test_replica_execute_survives_independent_process_exit_at_committed_boundaries(replica_target, boundary):
    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    original = await h.store.get_vector_replica_receipt(operation_id)
    program = '''
import asyncio, os, sys
from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.infrastructure.redis_vector_store import RedisVectorStore
class CrashVector(RedisVectorStore):
    async def upsert(self, **kwargs):
        result = await super().upsert(**kwargs)
        if sys.argv[2] == "redis_committed": os._exit(73)
        return result
class CrashStore(PostgresVectorMemoryStore):
    async def record_vector_replica_observation(self, *args, **kwargs):
        result = await super().record_vector_replica_observation(*args, **kwargs)
        if kwargs["verified"] and sys.argv[2] == "receipt_committed": os._exit(73)
        return result
async def run():
    settings = get_settings()
    vector = CrashVector(settings.database.redis_url)
    await MemoryRuntimeService(CrashStore(settings), vector_store=vector).repair_vector_replica(sys.argv[1])
    raise AssertionError("fault boundary was not reached")
asyncio.run(run())
'''
    env = maintenance_environment(h)
    process = await asyncio.to_thread(subprocess.run,
        [sys.executable, "-c", program, operation_id, boundary], env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert process.returncode == 73, (process.stdout, process.stderr)
    receipt = await h.store.get_vector_replica_receipt(operation_id)
    assert receipt.original_intent() == original.original_intent() and receipt.intent_at == original.intent_at
    assert receipt.status == ("intent_recorded" if boundary == "redis_committed" else "verified")
    committed = await h.redis._client.hgetall(target.redis_key)
    assert committed[b"embedding"] == h.redis.pack_vector(source.embedding)

    recovered = await cli(h, operation_id, execute=True)

    assert recovered.returncode == 0, (recovered.stdout, recovered.stderr)
    assert json.loads(recovered.stdout)["redis_write_attempted"] is False
    confirmed = await h.store.get_vector_replica_receipt(operation_id)
    assert confirmed.status == "verified" and confirmed.original_intent() == receipt.original_intent()
    assert confirmed.intent_at == original.intent_at and await h.store.get_vector_record(source.id) == source
    if boundary == "receipt_committed":
        assert confirmed == receipt
    assert await h.redis._client.hgetall(target.redis_key) == committed


@pytest.mark.asyncio
async def test_replica_execute_rechecks_target_after_index_await_before_upsert(replica_target, monkeypatch):
    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    before = originals(h)
    create = h.redis.create_index

    async def create_then_drift(**kwargs):
        result = await create(**kwargs)
        prefix = h.redis.prefix
        monkeypatch.setattr(h.redis, "prefix", lambda entity, version: prefix(entity, version) + "changed:")
        return result

    monkeypatch.setattr(h.redis, "create_index", create_then_drift)
    with pytest.raises(RuntimeError, match="target changed"):
        await h.service.repair_vector_replica(operation_id)
    assert originals(h) == before and not await h.redis._client.exists(target.redis_key)
    assert not await h.redis._client.exists(target.redis_key.replace(source.id, "changed:" + source.id))


@pytest.mark.asyncio
async def test_concurrent_replica_repairs_reuse_one_original_confirmation(replica_target, monkeypatch, caplog):
    from src.application.context.memory_runtime_service import MemoryRuntimeService

    h = replica_target
    caplog.set_level("INFO", logger="src.infrastructure.postgres_memory_vector_replica_operations")
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    original = await h.store.get_vector_replica_receipt(operation_id)
    observe = h.store.record_vector_replica_observation
    both_confirming, first_committed = asyncio.Event(), asyncio.Event()
    entries, committed = [], []

    async def serialize_competing_confirmations(*args, **kwargs):
        if not kwargs["verified"]:
            return await observe(*args, **kwargs)
        entries.append(len(entries))
        ordinal = len(entries)
        if ordinal == 2:
            both_confirming.set()
        await asyncio.wait_for(both_confirming.wait(), 15)
        if ordinal == 2:
            await asyncio.wait_for(first_committed.wait(), 15)
        result = await observe(*args, **kwargs)
        committed.append(result)
        if ordinal == 1:
            first_committed.set()
        return result

    monkeypatch.setattr(h.store, "record_vector_replica_observation", serialize_competing_confirmations)
    services = [MemoryRuntimeService(h.store, vector_store=h.redis) for _ in range(2)]
    results = await asyncio.gather(*(service.repair_vector_replica(operation_id) for service in services),
        return_exceptions=True)

    assert not any(isinstance(result, BaseException) for result in results), [repr(result) for result in results]
    assert len({result.replica_operation_id for result in results}) == 1
    confirmed = await h.store.get_vector_replica_receipt(operation_id)
    assert confirmed.original_intent() == original.original_intent() and confirmed.intent_at == original.intent_at
    assert confirmed.status == "verified" and committed == [confirmed, confirmed]
    assert any(record.getMessage() == "memory_vector_replica_confirmation_reused"
        and record.operation_id == operation_id and record.receipt_status == "verified" for record in caplog.records)
    assert await h.store.get_vector_record(source.id) == source
    assert await h.redis._client.hget(target.redis_key, "embedding") == h.redis.pack_vector(source.embedding)
    before = originals(h)
    repeated = await asyncio.gather(*(service.repair_vector_replica(operation_id) for service in services))
    assert all(not result.redis_write_attempted for result in repeated) and originals(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["snapshot", "target_read"])
async def test_replica_repair_accepts_same_operation_confirmed_by_another_store(replica_target, monkeypatch, boundary):
    from src.application.context.memory_runtime_service import MemoryRuntimeService

    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    winner = MemoryRuntimeService(PostgresVectorMemoryStore(h.settings), vector_store=h.redis)
    load, match = h.store.load_vector_replica_diagnostic, h.redis.matches_replica
    finished = []

    async def win():
        # The winner uses its own PG store/transactions and the real publisher.
        with monkeypatch.context() as isolated:
            isolated.setattr(h.redis, "matches_replica", match)
            result = await winner.repair_vector_replica(operation_id)
        finished.append((result, await h.store.get_vector_replica_receipt(operation_id)))

    async def snapshot_then_win(identity):
        snapshot = await load(identity)
        await win()
        return snapshot

    async def read_then_win(**kwargs):
        matching = await match(**kwargs)
        if not finished:
            await win()
        return matching

    if boundary == "snapshot":
        monkeypatch.setattr(h.store, "load_vector_replica_diagnostic", snapshot_then_win)
    else:
        monkeypatch.setattr(h.redis, "matches_replica", read_then_win)

    result = await h.service.repair_vector_replica(operation_id)

    assert result.replica_operation_id == operation_id
    assert await h.store.get_vector_replica_receipt(operation_id) == finished[0][1]
    assert await h.store.get_vector_record(source.id) == source
    assert await h.redis._client.hget(target.redis_key, "embedding") == h.redis.pack_vector(source.embedding)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT count(*) AS total FROM {h.store._vector_replica_operations.table}")
        assert cur.fetchone()["total"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["intent_time", "verified_time", "status_regression"])
async def test_replica_confirmation_forward_rule_still_rejects_rewritten_originals(replica_target, monkeypatch, mutation):
    h = replica_target
    verified = mutation != "intent_time"
    source, target, operation_id = await prepared(h, verified=verified, version=h.version)
    snapshot = await h.store.load_vector_replica_diagnostic(operation_id)
    original = snapshot.receipt
    if mutation == "intent_time":
        changed = original.model_copy(update={"status": "verified", "verified_at": original.intent_at,
            "intent_at": original.intent_at + timedelta(seconds=1)})
    elif mutation == "verified_time":
        changed = original.model_copy(update={"verified_at": original.verified_at + timedelta(seconds=1)})
    else:
        changed = original.model_copy(update={"status": "intent_recorded", "verified_at": None})
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.store._vector_replica_operations.table} SET record=%s::jsonb WHERE replica_operation_id=%s",
            (changed.model_dump_json(), operation_id))
    before, redis_before = originals(h), await h.redis._client.hgetall(target.redis_key)

    async def stale_snapshot(identity):
        assert identity == operation_id
        return snapshot

    monkeypatch.setattr(h.store, "load_vector_replica_diagnostic", stale_snapshot)
    with pytest.raises(RuntimeError, match="receipt changed"):
        await h.service.repair_vector_replica(operation_id)

    assert originals(h) == before and await h.store.get_vector_record(source.id) == source
    assert await h.redis._client.hgetall(target.redis_key) == redis_before


@pytest.mark.asyncio
async def test_confirmation_race_does_not_upgrade_a_read_only_target_observation(replica_target, monkeypatch):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics
    from src.schemas.memory_vector_replica import memory_vector_replica_metadata

    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    await h.redis.upsert(entity="memory", embedding_version=h.version, point_id=source.id,
        vector=source.embedding, metadata=memory_vector_replica_metadata(source), source_updated_at=source.updated_at)
    match = h.redis.matches_replica
    confirmations = []

    async def read_then_confirm(**kwargs):
        result = await match(**kwargs)
        confirmations.append(await PostgresVectorMemoryStore(h.settings).record_vector_replica_observation(
            source, target, verified=True))
        return result

    monkeypatch.setattr(h.redis, "matches_replica", read_then_confirm)
    report = await MemoryVectorReplicaDiagnostics(h.store, h.redis).inspect(operation_id)

    assert report.target_checked is True and report.target_status == "unknown"
    assert report.reason_code == "source_or_receipt_changed" and report.automatic_replay_allowed is False
    assert report.source.receipt_status == "intent_recorded" and report.source_recheck.receipt_status == "verified"
    assert await h.store.get_vector_replica_receipt(operation_id) == confirmations[0]


def competing_replica_cli_process(settings_data, operation_id, ordinal, ready, release, first_committed, results):
    from contextlib import redirect_stdout, redirect_stderr
    from io import StringIO
    from src.core.config import Settings
    from src.cli import reconcile_memory_vector_replica as command

    class CoordinatedStore(PostgresVectorMemoryStore):
        async def load_vector_replica_diagnostic(self, identity):
            snapshot = await super().load_vector_replica_diagnostic(identity)
            assert snapshot.receipt.status == "intent_recorded"
            ready.set()
            assert await asyncio.to_thread(release.wait, 30), "both CLI snapshots were not released"
            return snapshot

        async def record_vector_replica_observation(self, *args, **kwargs):
            if kwargs["verified"] and ordinal == 1:
                assert await asyncio.to_thread(first_committed.wait, 30), "the first CLI did not confirm"
            receipt = await super().record_vector_replica_observation(*args, **kwargs)
            if kwargs["verified"] and ordinal == 0:
                first_committed.set()
            return receipt

    command.get_settings = lambda: Settings.model_validate(settings_data)
    command.PostgresVectorMemoryStore = CoordinatedStore
    sys.argv = ["reconcile_memory_vector_replica", "--operation-id", operation_id, "--execute"]
    stdout, stderr = StringIO(), StringIO()
    returncode = 1
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            command.main()
        returncode = 0
    except SystemExit as exc:
        returncode = exc.code
    finally:
        results.put((returncode, stdout.getvalue(), stderr.getvalue()))


@pytest.mark.asyncio
async def test_independent_competing_replica_clis_finish_one_original_receipt(replica_target):
    import multiprocessing

    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    original = await h.store.get_vector_replica_receipt(operation_id)
    ctx = multiprocessing.get_context("spawn")
    ready, release, first_committed, output = [ctx.Event(), ctx.Event()], ctx.Event(), ctx.Event(), ctx.Queue()
    children = [ctx.Process(target=competing_replica_cli_process, args=(
        h.settings.model_dump(mode="json"), operation_id, index, ready[index], release, first_committed, output,
    )) for index in range(2)]
    for child in children:
        child.start()
    try:
        assert all(await asyncio.gather(*(asyncio.to_thread(event.wait, 30) for event in ready)))
        release.set()
        await asyncio.gather(*(asyncio.to_thread(child.join, 40) for child in children))
        assert all(child.exitcode == 0 for child in children), [child.exitcode for child in children]
        reports = [await asyncio.to_thread(output.get, True, 10) for _ in children]
        assert all(code == 0 for code, _stdout, _stderr in reports), reports
        assert all(json.loads(stdout)["replica_operation_id"] == operation_id for _code, stdout, _stderr in reports)
        confirmed = await h.store.get_vector_replica_receipt(operation_id)
        assert confirmed.status == "verified" and confirmed.original_intent() == original.original_intent()
        assert confirmed.intent_at == original.intent_at and await h.store.get_vector_record(source.id) == source
        assert await h.redis._client.hget(target.redis_key, "embedding") == h.redis.pack_vector(source.embedding)
        before = originals(h)
        replay = await cli(h, operation_id, execute=True)
        assert replay.returncode == 0, (replay.stdout, replay.stderr)
        assert json.loads(replay.stdout)["redis_write_attempted"] is False and originals(h) == before
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"SELECT count(*) AS total FROM {h.store._vector_replica_operations.table}")
            assert cur.fetchone()["total"] == 1
    finally:
        for child in children:
            if child.is_alive():
                child.kill()
            await asyncio.to_thread(child.join, 10)
            child.close()
        output.close()
        output.join_thread()


@pytest.mark.asyncio
async def test_recorded_target_query_cli_preserves_history_without_changing_replica(replica_target):
    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version)
    before, redis_before = originals(h), await h.redis._client.hgetall(target.redis_key)
    query_id = "query-" + h.version

    process = await cli(h, operation_id, record_query=query_id)

    assert process.returncode == 0, (process.stdout, process.stderr)
    record = json.loads(process.stdout)
    assert record["query_id"] == query_id and record["status"] == "recorded"
    assert record["scope"] == "memory_vector_replica_target_query_only"
    assert record["observation"]["target_status"] == "matching" and record["automatic_replay_allowed"] is False
    assert originals(h) == before and await h.redis._client.hgetall(target.redis_key) == redis_before
    assert "private-" not in process.stdout + process.stderr and "redis_key" not in process.stdout
    await h.redis._client.delete(target.redis_key)
    history = await cli(h, operation_id, read_query=query_id)
    assert history.returncode == 0, (history.stdout, history.stderr)
    assert json.loads(history.stdout)["query"] == record
    assert not await h.redis._client.exists(target.redis_key) and await h.store.get_vector_record(source.id) == source


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError, asyncio.CancelledError])
async def test_target_query_read_failure_keeps_original_request_without_redis_replay(replica_target, monkeypatch, error):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, target, operation_id = await prepared(h, version=h.version)
    before = originals(h)
    match, reads = h.redis.matches_replica, []
    query_id = "pending-" + h.version

    async def read_but_result_lost(**kwargs):
        reads.append(await match(**kwargs))
        raise error("private-target-observation-lost")

    monkeypatch.setattr(h.redis, "matches_replica", read_but_result_lost)
    with pytest.raises(error, match="observation-lost"):
        await MemoryVectorReplicaDiagnostics(h.store, h.redis).record_query(operation_id, query_id)
    pending = await h.store.get_vector_replica_target_query(operation_id, query_id)
    assert pending.status == "requested" and pending.observation is None and pending.recorded_at is None
    repeated = await MemoryVectorReplicaDiagnostics(PostgresVectorMemoryStore(h.settings), h.redis).record_query(
        operation_id, query_id)
    assert repeated == pending and reads == [True]
    assert originals(h) == before and await h.redis._client.exists(target.redis_key)


def query_rows(h):
    table = derived_postgres_table(h.settings.database.postgres_memory_table, "vec_queries")
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) AS relation", (table,))
        if cur.fetchone()["relation"] is None:
            return None
        cur.execute(f"SELECT to_jsonb(r) AS record FROM {table} r ORDER BY 1")
        return cur.fetchall()


@pytest.mark.asyncio
async def test_target_query_lookup_of_missing_store_never_initializes_it(memory_backfill):
    h = memory_backfill
    before = originals(h)
    process = await cli(h, "unrecorded", read_query="unrecorded")
    assert process.returncode == 0, (process.stdout, process.stderr)
    report = json.loads(process.stdout)
    assert report["scope"] == "memory_vector_replica_target_query_history_only" and report["query"] is None
    assert originals(h) == before and query_rows(h) is None


@pytest.mark.asyncio
async def test_competing_same_query_id_only_dispatches_one_real_redis_read(replica_target, monkeypatch):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, _target, operation_id = await prepared(h, version=h.version)
    match, reads = h.redis.matches_replica, []

    async def counted(**kwargs):
        result = await match(**kwargs)
        reads.append(result)
        return result

    monkeypatch.setattr(h.redis, "matches_replica", counted)
    services = [MemoryVectorReplicaDiagnostics(PostgresVectorMemoryStore(h.settings), h.redis) for _ in range(2)]
    results = await asyncio.gather(*(service.record_query(operation_id, "competing") for service in services))
    final = await h.store.get_vector_replica_target_query(operation_id, "competing")
    assert final.status == "recorded" and final.observation.target_status == "matching" and reads == [True]
    assert all(result.query_id == final.query_id and result.request == final.request for result in results)
    assert len(query_rows(h)) == 1


@pytest.mark.asyncio
async def test_target_query_result_is_immutable_and_bound_to_its_operation(replica_target):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, _target, operation_id = await prepared(h, version=h.version)
    result = await MemoryVectorReplicaDiagnostics(h.store, h.redis).record_query(operation_id, "immutable")
    pending = result.model_copy(update={"status": "requested", "observation": None, "recorded_at": None})
    before = query_rows(h)
    assert await h.store.record_vector_replica_target_query(pending, result.observation) == result
    changed = result.observation.model_copy(update={"target_status": "not_matching", "reason_code": "target_not_matching"})
    with pytest.raises(ValueError, match="immutable"):
        await h.store.record_vector_replica_target_query(pending, changed)
    with pytest.raises(ValueError, match="different operation"):
        await h.store.get_vector_replica_target_query("another-operation", result.query_id)
    assert query_rows(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["begin", "finish"])
@pytest.mark.parametrize("mutation", ["query", "source", "receipt"])
async def test_target_query_transactions_reject_changed_postimages(replica_target, boundary, mutation):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, _target, operation_id = await prepared(h, version=h.version)
    snapshot = await h.store.load_vector_replica_diagnostic(operation_id)
    pending, created = await h.store.begin_vector_replica_target_query(snapshot, "seed")
    assert created
    observation = await MemoryVectorReplicaDiagnostics(h.store, h.redis)._inspect(operation_id, snapshot=snapshot)
    table = h.store._vector_replica_queries.table
    function = h.settings.database.postgres_memory_table + "_replica_fault"
    event = "INSERT" if boundary == "begin" else "UPDATE"
    if mutation == "query":
        timing, body = "BEFORE", "NEW.record=jsonb_set(NEW.record,'{schema_version}','2'::jsonb);"
    elif mutation == "source":
        timing, body = "AFTER", (f"UPDATE {h.settings.database.postgres_memory_table} "
            "SET metadata=jsonb_set(metadata,'{environment}','\"query-trigger\"'::jsonb);")
    else:
        timing, body = "AFTER", (f"UPDATE {h.store._vector_replica_operations.table} SET record="
            "jsonb_set(jsonb_set(record,'{status}','\"intent_recorded\"'::jsonb),'{verified_at}','null'::jsonb);")
    before, queries_before = originals(h), query_rows(h)
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                f"BEGIN {body} RETURN NEW; END $$")
            cur.execute(f"CREATE TRIGGER query_fault {timing} {event} ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION {function}()")
        with pytest.raises((ValueError, RuntimeError)):
            if boundary == "begin":
                await h.store.begin_vector_replica_target_query(snapshot, "fault")
            else:
                await h.store.record_vector_replica_target_query(pending, observation)
        assert originals(h) == before and query_rows(h) == queries_before
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TRIGGER IF EXISTS query_fault ON {table}")
            cur.execute(f"DROP FUNCTION IF EXISTS {function}()")


@pytest.mark.asyncio
async def test_recorded_query_commit_ack_loss_reuses_history_without_contacting_redis(replica_target, monkeypatch):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, _target, operation_id = await prepared(h, version=h.version)
    record = h.store.record_vector_replica_target_query

    async def saved_then_ack_lost(*args):
        await record(*args)
        raise ConnectionError("private-query-commit-ack-lost")

    monkeypatch.setattr(h.store, "record_vector_replica_target_query", saved_then_ack_lost)
    with pytest.raises(ConnectionError, match="ack-lost"):
        await MemoryVectorReplicaDiagnostics(h.store, h.redis).record_query(operation_id, "ack-lost")
    saved = await h.store.get_vector_replica_target_query(operation_id, "ack-lost")
    assert saved.status == "recorded" and saved.observation.target_status == "matching"
    replay = await cli(h, operation_id, record_query="ack-lost", redis_url="redis://127.0.0.1:1/0")
    assert replay.returncode == 0, (replay.stdout, replay.stderr)
    assert json.loads(replay.stdout) == saved.model_dump(mode="json")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["request_committed", "observation_read"])
async def test_target_query_process_exit_keeps_pending_history_without_redis_replay(replica_target, boundary):
    h = replica_target
    _source, target, operation_id = await prepared(h, version=h.version)
    before, redis_before = originals(h), await h.redis._client.hgetall(target.redis_key)
    program = '''
import asyncio, os, sys
from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics
from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.infrastructure.redis_vector_store import RedisVectorStore
class CrashStore(PostgresVectorMemoryStore):
    async def begin_vector_replica_target_query(self, *args):
        result = await super().begin_vector_replica_target_query(*args)
        if sys.argv[2] == "request_committed": os._exit(74)
        return result
class CrashVector(RedisVectorStore):
    async def matches_replica(self, **kwargs):
        result = await super().matches_replica(**kwargs)
        if sys.argv[2] == "observation_read": os._exit(74)
        return result
async def run():
    settings = get_settings()
    await MemoryVectorReplicaDiagnostics(CrashStore(settings), CrashVector(settings.database.redis_url)).record_query(sys.argv[1], "crash-query")
    raise AssertionError("fault boundary was not reached")
asyncio.run(run())
'''
    env = maintenance_environment(h)
    process = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", program, operation_id, boundary],
        env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert process.returncode == 74, (process.stdout, process.stderr)
    pending = await h.store.get_vector_replica_target_query(operation_id, "crash-query")
    assert pending.status == "requested" and pending.observation is None
    replay = await cli(h, operation_id, record_query="crash-query", redis_url="redis://127.0.0.1:1/0")
    assert replay.returncode == 0, (replay.stdout, replay.stderr)
    assert json.loads(replay.stdout) == pending.model_dump(mode="json")
    assert originals(h) == before and await h.redis._client.hgetall(target.redis_key) == redis_before


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,expected", [("intent", "matching"), ("missing_key", "not_matching"),
    ("identity", "identity_mismatch"), ("source_race", "unknown")])
async def test_persisted_target_query_keeps_bounded_observation_semantics(replica_target, monkeypatch, fault, expected):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics
    from src.schemas.memory_vector_replica import memory_vector_replica_metadata

    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version, verified=fault != "intent")
    if fault == "intent":
        await h.redis.upsert(entity="memory", embedding_version=h.version, point_id=source.id,
            vector=source.embedding, metadata=memory_vector_replica_metadata(source), source_updated_at=source.updated_at)
    elif fault == "missing_key":
        await h.redis._client.delete(target.redis_key)
    before = originals(h)
    if fault == "identity":
        prefix = h.redis.prefix
        monkeypatch.setattr(h.redis, "prefix", lambda entity, version: prefix(entity, version) + "changed:")
    elif fault == "source_race":
        match = h.redis.matches_replica

        async def read_then_drift(**kwargs):
            result = await match(**kwargs)
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET stale=TRUE WHERE id=%s", (source.id,))
            return result

        monkeypatch.setattr(h.redis, "matches_replica", read_then_drift)
    record = await MemoryVectorReplicaDiagnostics(h.store, h.redis).record_query(operation_id, "bounded")
    assert record.status == "recorded" and record.observation.target_status == expected
    assert record.automatic_replay_allowed is False
    if fault != "source_race":
        assert originals(h) == before
    else:
        assert (await h.store.get_vector_record(source.id)).stale is True
    if fault == "intent":
        assert (await h.store.get_vector_replica_receipt(operation_id)).status == "intent_recorded"


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["memory_id", "source_updated_at", "receipt_status"])
async def test_target_query_rejects_snapshot_fields_unbound_to_original(replica_target, field):
    from dataclasses import replace

    h = replica_target
    _source, _target, operation_id = await prepared(h, version=h.version)
    snapshot = await h.store.load_vector_replica_diagnostic(operation_id)
    values = {"memory_id": "foreign-memory", "source_updated_at": snapshot.source.updated_at + timedelta(seconds=1),
        "receipt_status": "intent_recorded"}
    changed = replace(snapshot, observation=snapshot.observation.model_copy(update={field: values[field]}))
    before = originals(h)
    with pytest.raises(ValueError, match="snapshot"):
        await h.store.begin_vector_replica_target_query(changed, "unbound")
    assert originals(h) == before and query_rows(h) is None


@pytest.mark.asyncio
async def test_target_query_history_survives_loss_of_original_stores_and_target(replica_target):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, target, operation_id = await prepared(h, version=h.version)
    record = await MemoryVectorReplicaDiagnostics(h.store, h.redis).record_query(operation_id, "history")
    await h.redis._client.delete(target.redis_key)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"DROP TABLE {h.store._vector_replica_operations.table}")
        cur.execute(f"DROP TABLE {h.settings.database.postgres_memory_table}")
    before, queries_before = originals(h), query_rows(h)

    history = await cli(h, operation_id, read_query="history")

    assert history.returncode == 0, (history.stdout, history.stderr)
    report = json.loads(history.stdout)
    assert report["scope"] == "memory_vector_replica_target_query_history_only"
    assert report["query"] == record.model_dump(mode="json")
    assert originals(h) == before and query_rows(h) == queries_before
    assert not await h.redis._client.exists(target.redis_key)


@pytest.mark.asyncio
async def test_unreachable_original_target_query_records_unavailable_without_confirming_intent(replica_target):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    source, _target, _operation_id = await prepared(h, version=h.version)
    unreachable = RedisVectorStore("redis://127.0.0.1:1/0", socket_timeout_seconds=0.2)
    try:
        target = unreachable.memory_replica_target(source)
        receipt = await h.store.record_vector_replica_observation(source, target, verified=False)
        before = originals(h)
        record = await MemoryVectorReplicaDiagnostics(h.store, unreachable).record_query(
            receipt.replica_operation_id, "unavailable")
        assert record.status == "recorded" and record.observation.target_status == "unavailable"
        assert record.observation.error_type in {"ConnectionError", "TimeoutError"}
        assert record.observation.target_checked is False and originals(h) == before
    finally:
        await unreachable.close()


@pytest.mark.asyncio
async def test_unproven_source_never_initializes_a_query_or_contacts_redis(replica_target, monkeypatch):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    source, _target, operation_id = await prepared(h, version=h.version)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET stale=TRUE WHERE id=%s", (source.id,))
    before = originals(h)

    async def forbidden(*args, **kwargs):
        raise AssertionError("unproven source must not contact Redis")

    with monkeypatch.context() as guard:
        guard.setattr(h.redis._client, "execute_command", forbidden)
        with pytest.raises(ValueError, match="original verified source"):
            await MemoryVectorReplicaDiagnostics(h.store, h.redis).record_query(operation_id, "unproven")
    assert originals(h) == before and query_rows(h) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["version", "index"])
async def test_query_history_rejects_incompatible_or_misindexed_originals(replica_target, fault):
    from src.application.context.memory_vector_replica_diagnostics import MemoryVectorReplicaDiagnostics

    h = replica_target
    _source, _target, operation_id = await prepared(h, version=h.version)
    await MemoryVectorReplicaDiagnostics(h.store, h.redis).record_query(operation_id, "corrupted")
    assignment = {"version": "record=jsonb_set(record,'{schema_version}','2'::jsonb)",
        "index": "replica_operation_id=repeat('f',64)"}[fault]
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.store._vector_replica_queries.table} SET {assignment} WHERE query_id='corrupted'")
    before, queries_before = originals(h), query_rows(h)

    process = await cli(h, operation_id, read_query="corrupted")

    assert process.returncode == 1 and process.stdout == ""
    assert "error_type=" in process.stderr and "Traceback" not in process.stderr
    assert "private-" not in process.stderr
    assert originals(h) == before and query_rows(h) == queries_before


@pytest.mark.asyncio
async def test_recorded_repair_cli_keeps_one_attempt_and_replays_only_history(replica_target):
    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version)
    await h.redis._client.delete(target.redis_key)
    before = originals(h)

    process = await cli(h, operation_id, record_repair="repair-one")

    assert process.returncode == 0, (process.stdout, process.stderr)
    record = json.loads(process.stdout)
    assert record["scope"] == "memory_vector_replica_repair_attempt_only" and record["repair_id"] == "repair-one"
    assert record["status"] == "completed" and record["outcome"]["status"] == "completed"
    assert record["outcome"]["result"]["receipt_status"] == "verified"
    assert record["outcome"]["result"]["redis_write_attempted"] is True
    assert record["automatic_replay_allowed"] is False and record["replica_operation_id"] == operation_id
    assert originals(h) == before and await h.store.get_vector_record(source.id) == source
    assert "private-" not in process.stdout + process.stderr and "redis_key" not in process.stdout
    await h.redis._client.delete(target.redis_key)
    replay = await cli(h, operation_id, record_repair="repair-one", redis_url="redis://127.0.0.1:1/0")
    assert replay.returncode == 0 and json.loads(replay.stdout) == record, (replay.stdout, replay.stderr)
    history = await cli(h, operation_id, read_repair="repair-one")
    assert history.returncode == 0 and json.loads(history.stdout)["repair"] == record
    assert not await h.redis._client.exists(target.redis_key) and originals(h) == before


@pytest.mark.asyncio
async def test_recorded_repair_unknown_effect_keeps_original_intent_and_does_not_retry_id(replica_target, monkeypatch):
    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version, verified=False)
    upsert, calls = h.redis.upsert, []
    original = await h.store.get_vector_replica_receipt(operation_id)

    async def committed_but_ack_lost(**kwargs):
        calls.append(kwargs)
        await upsert(**kwargs)
        raise ConnectionError("private-repair-ack-lost")

    monkeypatch.setattr(h.redis, "upsert", committed_but_ack_lost)
    with pytest.raises(ConnectionError, match="ack-lost"):
        await h.service.repair_vector_replica(operation_id, repair_id="unknown-effect")
    saved = await h.store.get_vector_replica_repair(operation_id, "unknown-effect")
    assert saved.status == "unknown" and saved.outcome.status == "unknown"
    assert saved.outcome.result is None and saved.outcome.error_type == "ConnectionError"
    repeated = await h.service.repair_vector_replica(operation_id, repair_id="unknown-effect")
    assert repeated == saved and len(calls) == 1
    assert await h.store.get_vector_replica_receipt(operation_id) == original
    assert await h.redis._client.hget(target.redis_key, "embedding") == h.redis.pack_vector(source.embedding)


@pytest.mark.asyncio
async def test_recorded_repair_history_survives_original_sources_and_redis_disappearing(replica_target):
    h = replica_target
    _source, target, operation_id = await prepared(h, version=h.version)
    saved = await h.service.repair_vector_replica(operation_id, repair_id="survives-source")
    original_rows = originals(h)
    await h.redis._client.delete(target.redis_key)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"DROP TABLE {h.store._vector_replica_operations.table}")
        cur.execute(f"DROP TABLE {h.settings.database.postgres_memory_table}")
    before, repair_rows = originals(h), query_rows(h)

    history = await cli(h, operation_id, record_repair="survives-source", redis_url="redis://127.0.0.1:1/0")
    lookup = await cli(h, operation_id, read_repair="survives-source")

    assert history.returncode == 0 and json.loads(history.stdout) == saved.model_dump(mode="json")
    assert lookup.returncode == 0 and json.loads(lookup.stdout)["repair"] == saved.model_dump(mode="json")
    assert originals(h) == before and query_rows(h) == repair_rows
    assert not await h.redis._client.exists(target.redis_key) and original_rows[h.store._vector_replica_operations.table]


@pytest.mark.asyncio
async def test_recorded_repair_id_cannot_be_rebound_to_another_operation(replica_target):
    h = replica_target
    _source1, _target1, operation1 = await prepared(h, version=h.version)
    first = await h.service.repair_vector_replica(operation1, repair_id="global-id")
    source2, _target2, operation2 = await prepared(h, version=h.version + "-other", verified=False)
    # The second source is independently recorded without creating another Redis index.
    target2 = h.redis.memory_replica_target(source2)
    await h.store.record_vector_replica_observation(source2, target2, verified=False)
    before = originals(h)

    process = await cli(h, operation2, record_repair="global-id", redis_url="redis://127.0.0.1:1/0")

    assert process.returncode == 1 and process.stdout == ""
    assert "error_type=ValueError" in process.stderr
    assert originals(h) == before and await h.store.get_vector_replica_repair(operation1, "global-id") == first


def repair_rows(h):
    table = derived_postgres_table(h.settings.database.postgres_memory_table, "vec_repairs")
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regclass(%s) AS relation", (table,))
        if cur.fetchone()["relation"] is None:
            return None
        cur.execute(f"SELECT to_jsonb(r) AS record FROM {table} r ORDER BY 1")
        return cur.fetchall()


def repair_terminal_process(settings_data, operation_id, repair_id, boundary, entered):
    import multiprocessing
    import os
    import asyncio
    from src.application.context.memory_runtime_service import MemoryRuntimeService
    from src.core.config import Settings
    from src.infrastructure.postgres_memory_vector_replica_repairs import PostgresMemoryVectorReplicaRepairs
    from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
    from src.infrastructure.redis_vector_store import RedisVectorStore

    settings = Settings.model_validate(settings_data)
    blocked = multiprocessing.Event()
    if boundary == "before_commit":
        original = PostgresMemoryVectorReplicaRepairs.finish

        def pause_before_commit(self, cur, pending, outcome):
            result = original(self, cur, pending, outcome)
            entered.set()
            if not blocked.wait(90):
                raise TimeoutError("repair result commit gate expired")
            return result

        PostgresMemoryVectorReplicaRepairs.finish = pause_before_commit

    class ExitAfterCommitStore(PostgresVectorMemoryStore):
        async def record_vector_replica_repair(self, pending, outcome):
            result = await super().record_vector_replica_repair(pending, outcome)
            if boundary == "after_commit":
                entered.set()
                os._exit(76)
            return result

    store = ExitAfterCommitStore(settings)
    vector = RedisVectorStore(settings.database.redis_url)
    asyncio.run(MemoryRuntimeService(store, vector_store=vector).repair_vector_replica(
        operation_id, repair_id=repair_id))
    raise AssertionError("configured repair result exit boundary was not reached")


@pytest.mark.asyncio
async def test_completed_repair_history_survives_original_stores_and_redis_target_disappearing(replica_target):
    h = replica_target
    _source, target, operation_id = await prepared(h, version=h.version)
    completed = await h.service.repair_vector_replica(operation_id, repair_id="durable-history")
    history_before = repair_rows(h)
    await h.redis._client.delete(target.redis_key)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"DROP TABLE {h.store._vector_replica_operations.table}")
        cur.execute(f"DROP TABLE {h.settings.database.postgres_memory_table}")
    before = originals(h)

    same_id = await cli(h, operation_id, record_repair="durable-history", redis_url="redis://127.0.0.1:1/0")
    lookup = await cli(h, operation_id, read_repair="durable-history")

    assert same_id.returncode == 0 and json.loads(same_id.stdout) == completed.model_dump(mode="json")
    assert lookup.returncode == 0 and json.loads(lookup.stdout)["repair"] == completed.model_dump(mode="json")
    assert originals(h) == before and repair_rows(h) == history_before
    assert not await h.redis._client.exists(target.redis_key)


@pytest.mark.asyncio
async def test_concurrent_same_repair_id_publishes_once_and_returns_one_record(replica_target, monkeypatch):
    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version)
    service = h.service
    upsert, calls = h.redis.upsert, []

    async def counted(**kwargs):
        calls.append(kwargs)
        return await upsert(**kwargs)

    monkeypatch.setattr(h.redis, "upsert", counted)
    services = [type(service)(h.store, vector_store=h.redis) for _ in range(2)]
    results = await asyncio.gather(*(item.repair_vector_replica(operation_id, repair_id="concurrent") for item in services))
    record = await h.store.get_vector_replica_repair(operation_id, "concurrent")
    assert record.status == "completed" and record.outcome.result.receipt_status == "verified"
    assert all(result.repair_id == record.repair_id for result in results)
    assert {result.status for result in results} <= {"requested", "completed"} and len(repair_rows(h)) == 1
    assert len(calls) <= 1 and await h.store.get_vector_record(source.id) == source
    assert await h.redis.matches_replica(entity="memory", embedding_version=h.version, point_id=source.id,
        vector=source.embedding, metadata={"project_id": "", "case_version_id": "", "status": "active", "environment": "qa"},
        source_updated_at=source.updated_at)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["redis_committed", "receipt_committed"])
async def test_repair_id_process_exit_keeps_requested_record_and_never_replays(replica_target, boundary):
    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version, verified=False)
    program = '''
import asyncio, os, sys
from src.application.context.memory_runtime_service import MemoryRuntimeService
from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore
from src.infrastructure.redis_vector_store import RedisVectorStore
class CrashStore(PostgresVectorMemoryStore):
    async def record_vector_replica_observation(self, *args, **kwargs):
        result = await super().record_vector_replica_observation(*args, **kwargs)
        if kwargs["verified"] and sys.argv[2] == "receipt_committed": os._exit(75)
        return result
class CrashVector(RedisVectorStore):
    async def upsert(self, **kwargs):
        result = await super().upsert(**kwargs)
        if sys.argv[2] == "redis_committed": os._exit(75)
        return result
async def run():
    settings=get_settings(); store=CrashStore(settings); vector=CrashVector(settings.database.redis_url)
    await MemoryRuntimeService(store,vector_store=vector).repair_vector_replica(sys.argv[1],repair_id="process-exit")
    raise AssertionError("fault boundary was not reached")
asyncio.run(run())
'''
    process = await asyncio.to_thread(subprocess.run, [sys.executable, "-c", program, operation_id, boundary],
        env=maintenance_environment(h), capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert process.returncode == 75, (process.stdout, process.stderr)
    pending = await h.store.get_vector_replica_repair(operation_id, "process-exit")
    assert pending.status == "requested" and pending.outcome is None
    receipt = await h.store.get_vector_replica_receipt(operation_id)
    assert receipt.status == ("intent_recorded" if boundary == "redis_committed" else "verified")
    if boundary == "redis_committed":
        assert await h.redis._client.hget(target.redis_key, "embedding") == h.redis.pack_vector(source.embedding)
    history = await cli(h, operation_id, record_repair="process-exit", redis_url="redis://127.0.0.1:1/0")
    assert history.returncode == 0 and json.loads(history.stdout) == pending.model_dump(mode="json")
    assert await h.store.get_vector_replica_repair(operation_id, "process-exit") == pending


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["source", "receipt"])
async def test_repair_effect_with_original_drift_records_unknown_without_confirmation(replica_target, monkeypatch, mutation):
    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version, verified=False)
    original_receipt = await h.store.get_vector_replica_receipt(operation_id)
    upsert = h.redis.upsert
    changed_rows = []

    async def write_then_drift(**kwargs):
        result = await upsert(**kwargs)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if mutation == "source":
                cur.execute(f"UPDATE {h.settings.database.postgres_memory_table} SET stale=TRUE WHERE id=%s",
                    (source.id,))
            else:
                changed = original_receipt.model_copy(update={"intent_at": original_receipt.intent_at + timedelta(seconds=1)})
                cur.execute(f"UPDATE {h.store._vector_replica_operations.table} SET record=%s::jsonb "
                    "WHERE replica_operation_id=%s", (changed.model_dump_json(), operation_id))
        changed_rows.append(originals(h))
        return result

    monkeypatch.setattr(h.redis, "upsert", write_then_drift)

    with pytest.raises(RuntimeError):
        await h.service.repair_vector_replica(operation_id, repair_id="drifted-result")

    record = await h.store.get_vector_replica_repair(operation_id, "drifted-result")
    assert record.status == "unknown" and record.outcome.error_type == "RuntimeError"
    assert record.request.receipt_sha256 and record.automatic_replay_allowed is False
    current_receipt = await h.store.get_vector_replica_receipt(operation_id)
    assert current_receipt.status == "intent_recorded"
    if mutation == "receipt":
        assert current_receipt.intent_at == original_receipt.intent_at + timedelta(seconds=1)
    else:
        assert (await h.store.get_vector_record(source.id)).stale is True
    assert len(changed_rows) == 1 and await h.redis._client.exists(target.redis_key)
    replay = await h.service.repair_vector_replica(operation_id, repair_id="drifted-result")
    assert replay == record and await h.store.get_vector_replica_repair(operation_id, "drifted-result") == record


@pytest.mark.asyncio
async def test_completed_repair_commit_ack_loss_reuses_terminal_history_without_redis(replica_target, monkeypatch):
    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version)
    original = await h.store.get_vector_replica_receipt(operation_id)
    await h.redis._client.delete(target.redis_key)
    save, writes = h.store.record_vector_replica_repair, []

    async def commit_then_lose_ack(pending, outcome):
        record = await save(pending, outcome)
        writes.append(record)
        raise ConnectionError("private-repair-result-ack-lost")

    monkeypatch.setattr(h.store, "record_vector_replica_repair", commit_then_lose_ack)
    with pytest.raises(ConnectionError, match="ack-lost"):
        await h.service.repair_vector_replica(operation_id, repair_id="result-ack-loss")
    committed = await h.store.get_vector_replica_repair(operation_id, "result-ack-loss")
    assert committed.status == "completed" and committed.outcome.result.receipt_status == "verified"
    assert committed.outcome.result.redis_write_attempted is True
    assert len(writes) == 1 and await h.store.get_vector_replica_receipt(operation_id) == original
    await h.redis._client.delete(target.redis_key)
    replay = await cli(h, operation_id, record_repair="result-ack-loss", redis_url="redis://127.0.0.1:1/0")
    assert replay.returncode == 0 and json.loads(replay.stdout) == committed.model_dump(mode="json")
    assert await h.store.get_vector_replica_repair(operation_id, "result-ack-loss") == committed
    assert await h.store.get_vector_replica_receipt(operation_id) == original
    assert not await h.redis._client.exists(target.redis_key)


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation,reason", [
    ("journal_record", "durable status"), ("journal_identity", "journal index differs"),
])
async def test_repair_terminal_journal_postimage_mutation_rolls_back_confirmation(replica_target, mutation, reason):
    from src.schemas.memory_vector_replica import MemoryVectorReplicaRepairOutcome

    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version, verified=False)
    snapshot = await h.store.load_vector_replica_diagnostic(operation_id)
    pending, created = await h.store.begin_vector_replica_repair(snapshot, "postimage")
    assert created and pending.status == "requested"
    before_intent = await h.store.get_vector_replica_receipt(operation_id)
    result = await h.service._publish_vector_replica(source, target, expected_receipt=before_intent)
    outcome = MemoryVectorReplicaRepairOutcome(status="completed", result=result)
    table = h.store._vector_replica_repairs.table
    function = h.settings.database.postgres_memory_table + "_repair_postimage_fault"
    body = ({"journal_record": "NEW.record=jsonb_set(NEW.record,'{recorded_at}','null'::jsonb);",
        "journal_identity": "NEW.record=jsonb_set(NEW.record,'{repair_id}','\"foreign-repair\"'::jsonb);"})[mutation]
    before_rows = repair_rows(h)
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                f"BEGIN {body} RETURN NEW; END $$")
            cur.execute(f"CREATE TRIGGER repair_postimage_fault BEFORE UPDATE ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION {function}()")

        with pytest.raises(ValueError, match=reason):
            await h.store.record_vector_replica_repair(pending, outcome)

        assert await h.store.get_vector_replica_repair(operation_id, "postimage") == pending
        assert repair_rows(h) == before_rows
        assert (await h.store.get_vector_replica_receipt(operation_id)).status == "verified"
        assert await h.store.get_vector_record(source.id) == source
        assert await h.redis.matches_replica(entity="memory", embedding_version=h.version, point_id=source.id,
            vector=source.embedding, metadata={"project_id": "", "case_version_id": "", "status": "active", "environment": "qa"},
            source_updated_at=source.updated_at)
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TRIGGER IF EXISTS repair_postimage_fault ON {table}")
            cur.execute(f"DROP FUNCTION IF EXISTS {function}()")


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["before_commit", "after_commit"])
async def test_repair_result_transaction_process_exit_has_atomic_same_id_recovery(replica_target, boundary):
    import multiprocessing

    h = replica_target
    source, target, operation_id = await prepared(h, version=h.version, verified=False)
    ctx = multiprocessing.get_context("spawn")
    entered = ctx.Event()
    child = ctx.Process(target=repair_terminal_process, args=(
        h.settings.model_dump(mode="json"), operation_id, "terminal-process", boundary, entered,
    ))
    child.start()
    try:
        assert await asyncio.to_thread(entered.wait, 35), "repair result process did not reach its SQL boundary"
        if boundary == "before_commit":
            child.kill()
        await asyncio.to_thread(child.join, 15)
        assert child.exitcode is not None and child.exitcode != 0
        history = await h.store.get_vector_replica_repair(operation_id, "terminal-process")
        if boundary == "before_commit":
            assert history.status == "requested" and history.outcome is None
        else:
            assert history.status == "completed" and history.outcome.result.receipt_status == "verified"
            assert history.outcome.result.redis_write_attempted is True
        assert (await h.store.get_vector_replica_receipt(operation_id)).status == "verified"
        assert await h.redis.matches_replica(entity="memory", embedding_version=h.version, point_id=source.id,
            vector=source.embedding, metadata={"project_id": "", "case_version_id": "", "status": "active", "environment": "qa"},
            source_updated_at=source.updated_at)
        before, rows = originals(h), repair_rows(h)
        await h.redis._client.delete(target.redis_key)
        replay = await cli(h, operation_id, record_repair="terminal-process", redis_url="redis://127.0.0.1:1/0")
        assert replay.returncode == 0, (replay.stdout, replay.stderr)
        assert json.loads(replay.stdout)["status"] == history.status
        assert await h.store.get_vector_replica_repair(operation_id, "terminal-process") == history
        assert originals(h) == before and repair_rows(h) == rows
        assert not await h.redis._client.exists(target.redis_key)
    finally:
        if child.is_alive():
            child.kill()
        await asyncio.to_thread(child.join, 10)
        child.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["replica_operation_id", "memory_id", "source_updated_at"])
async def test_repair_completed_result_must_match_frozen_request(replica_target, field):
    from src.schemas.memory_vector_replica import MemoryVectorReplicaRepairOutcome, MemoryVectorReplicaRepairResult

    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    snapshot = await h.store.load_vector_replica_diagnostic(operation_id)
    pending, created = await h.store.begin_vector_replica_repair(snapshot, "bound-result")
    assert created
    result = await h.service._publish_vector_replica(source, target, expected_receipt=snapshot.receipt)
    replacement = {"replica_operation_id": "f" * 64, "memory_id": "another-memory",
        "source_updated_at": source.updated_at + timedelta(seconds=1)}[field]
    altered = MemoryVectorReplicaRepairResult.model_validate({**result.model_dump(), field: replacement})
    outcome = MemoryVectorReplicaRepairOutcome(status="completed", result=altered)
    before, history_before = originals(h), repair_rows(h)

    with pytest.raises(ValueError, match="result differs from its frozen request"):
        await h.store.record_vector_replica_repair(pending, outcome)

    assert originals(h) == before and repair_rows(h) == history_before
    assert await h.store.get_vector_replica_repair(operation_id, "bound-result") == pending


@pytest.mark.asyncio
async def test_repair_completed_record_requires_the_verified_replica_receipt(replica_target):
    from src.schemas.memory_vector_replica import MemoryVectorReplicaRepairOutcome

    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    snapshot = await h.store.load_vector_replica_diagnostic(operation_id)
    pending, _created = await h.store.begin_vector_replica_repair(snapshot, "receipt-proof")
    result = await h.service._publish_vector_replica(source, target, expected_receipt=snapshot.receipt)
    # Reproduce loss/regression of the actual committed confirmation before the
    # separate repair-result transaction. A result DTO alone is no PG proof.
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"UPDATE {h.store._vector_replica_operations.table} SET record=%s::jsonb "
            "WHERE replica_operation_id=%s", (snapshot.receipt.model_dump_json(), operation_id))
    before, history_before = originals(h), repair_rows(h)

    with pytest.raises(ValueError, match="verified replica receipt"):
        await h.store.record_vector_replica_repair(pending,
            MemoryVectorReplicaRepairOutcome(status="completed", result=result))

    assert originals(h) == before and repair_rows(h) == history_before


@pytest.mark.asyncio
async def test_repair_terminal_cannot_be_rewritten_by_passing_terminal_as_pending(replica_target):
    from src.schemas.memory_vector_replica import MemoryVectorReplicaRepairOutcome

    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    snapshot = await h.store.load_vector_replica_diagnostic(operation_id)
    pending, _created = await h.store.begin_vector_replica_repair(snapshot, "immutable-terminal")
    result = await h.service._publish_vector_replica(source, target, expected_receipt=snapshot.receipt)
    unknown = await h.store.record_vector_replica_repair(pending,
        MemoryVectorReplicaRepairOutcome(status="unknown", error_type="ConnectionError"))
    before, history_before = originals(h), repair_rows(h)

    with pytest.raises(ValueError, match="requested original"):
        await h.store.record_vector_replica_repair(unknown,
            MemoryVectorReplicaRepairOutcome(status="completed", result=result))

    assert originals(h) == before and repair_rows(h) == history_before


@pytest.mark.asyncio
async def test_repair_terminal_reuse_still_requires_the_original_request_time(replica_target):
    from src.schemas.memory_vector_replica import MemoryVectorReplicaRepairOutcome

    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    snapshot = await h.store.load_vector_replica_diagnostic(operation_id)
    pending, _created = await h.store.begin_vector_replica_repair(snapshot, "request-time")
    result = await h.service._publish_vector_replica(source, target, expected_receipt=snapshot.receipt)
    outcome = MemoryVectorReplicaRepairOutcome(status="completed", result=result)
    completed = await h.store.record_vector_replica_repair(pending, outcome)
    changed = pending.model_copy(update={"requested_at": pending.requested_at + timedelta(seconds=1)})
    before, history_before = originals(h), repair_rows(h)

    with pytest.raises(ValueError, match="request changed"):
        await h.store.record_vector_replica_repair(changed, outcome)

    assert originals(h) == before and repair_rows(h) == history_before
    assert await h.store.record_vector_replica_repair(pending, outcome) == completed


@pytest.mark.asyncio
@pytest.mark.parametrize("mutation", ["source", "verified_at"])
async def test_completed_repair_transaction_rejects_authority_changed_by_trigger(replica_target, mutation):
    from src.schemas.memory_vector_replica import MemoryVectorReplicaRepairOutcome

    h = replica_target
    source, target, operation_id = await prepared(h, verified=False, version=h.version)
    snapshot = await h.store.load_vector_replica_diagnostic(operation_id)
    pending, _created = await h.store.begin_vector_replica_repair(snapshot, "proof-postimage")
    result = await h.service._publish_vector_replica(source, target, expected_receipt=snapshot.receipt)
    table, function = h.store._vector_replica_repairs.table, h.settings.database.postgres_memory_table + "_replica_fault"
    if mutation == "source":
        body = f"UPDATE {h.settings.database.postgres_memory_table} SET stale=TRUE;"
    else:
        body = (f"UPDATE {h.store._vector_replica_operations.table} SET record=jsonb_set(record,'{{verified_at}}',"
            "to_jsonb((record->>'verified_at')::timestamptz + interval '1 second'));")
    before, history_before = originals(h), repair_rows(h)
    try:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$ "
                f"BEGIN {body} RETURN NEW; END $$")
            cur.execute(f"CREATE TRIGGER repair_proof_fault AFTER UPDATE ON {table} "
                f"FOR EACH ROW EXECUTE FUNCTION {function}()")
        with pytest.raises(RuntimeError, match="changed authority"):
            await h.store.record_vector_replica_repair(pending,
                MemoryVectorReplicaRepairOutcome(status="completed", result=result))
        assert originals(h) == before and repair_rows(h) == history_before
        assert await h.store.get_vector_replica_repair(operation_id, "proof-postimage") == pending
    finally:
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP TRIGGER IF EXISTS repair_proof_fault ON {table}")
            cur.execute(f"DROP FUNCTION IF EXISTS {function}()")
