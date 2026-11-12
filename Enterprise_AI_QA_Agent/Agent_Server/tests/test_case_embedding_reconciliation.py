"""Read case embedding facts in one snapshot without gaining execution rights."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_case_embedding_application import case_vector_job, prepared_application, handler
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore as VectorStore
from src.infrastructure.redis_task_queue import QueuedTask
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from src.schemas.case_embedding_operation import CaseEmbeddingRequest
from src.schemas.framework_approval import approval_value_hash
from tests.test_embedding_job_recovery import expire
from tests.test_embedding_job_recovery import embedding_job
from tests.test_embedding_sdk_attempts import embedding_endpoint
from tests.test_memory_embedding_backfill_receipts import maintenance_environment


def originals(h):
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        result = {}
        for table in (h.jobs._table, h.vectors._table, h.vectors._case_table, h.vectors._version_table):
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            if cur.fetchone()["relation"] is None:
                result[table] = None
            else:
                cur.execute(f"SELECT to_jsonb(original) AS record FROM {table} original ORDER BY 1")
                result[table] = cur.fetchall()
        return result


def cli_environment(h):
    environment = maintenance_environment(h)
    for field in ("postgres_embedding_job_table", "postgres_test_case_table", "postgres_test_case_version_table",
        "postgres_test_case_embedding_table"):
        environment["DATABASE__" + field.upper()] = getattr(h.settings.database, field)
    environment["DATABASE__REDIS_URL"] = "redis://127.0.0.1:1/0"
    return environment


@pytest.mark.asyncio
async def test_reconciliation_does_not_adopt_an_unrecorded_job_or_create_evidence(case_vector_job):
    h = case_vector_job
    before = originals(h)
    report = await h.vectors.reconcile_application(h.payload["task_id"])
    assert report.status == "not_recorded" and report.job_status == "queued"
    assert report.automatic_replay_allowed is False and not report.response_recorded
    assert originals(h) == before


@pytest.mark.asyncio
async def test_independent_cli_reads_saved_response_without_loading_model_configuration(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await prepared_application(h, endpoint)
        before = originals(h)
        result = await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "src.cli.reconcile_case_embedding",
            "--task-id", h.payload["task_id"]], env=cli_environment(h), capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert result.returncode == 0, (result.stdout, result.stderr)
        report = json.loads(result.stdout)
        assert report["status"] == "response_saved" and report["automatic_replay_allowed"] is False
        assert len(endpoint.requests) == 1 and originals(h) == before
        for private in ("Valid login", "must-not-leak", "fixture-local-http-only", "vectors", "invocation_id"):
            assert private not in result.stdout + result.stderr


@pytest.mark.asyncio
async def test_absent_stores_are_not_initialized_by_observation(case_vector_job):
    h = case_vector_job
    settings = h.settings.model_copy(deep=True)
    names = []
    for field in ("postgres_embedding_job_table", "postgres_test_case_table", "postgres_test_case_version_table", "postgres_test_case_embedding_table"):
        name = "case_observe_absent_" + uuid4().hex[:12]
        setattr(settings.database, field, name)
        names.append(name)
    before = originals(h)
    report = await VectorStore(settings).reconcile_application("unrecorded-job")
    assert report.status == "not_recorded" and report.reason_code == "job_store_missing"
    assert not any((report.job_store_present, report.case_store_present, report.version_store_present, report.vector_store_present))
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        for name in names:
            cur.execute("SELECT to_regclass(%s) AS relation", (name,))
            assert cur.fetchone()["relation"] is None
    assert originals(h) == before


@pytest.mark.asyncio
async def test_existing_store_with_missing_job_does_not_mean_no_effect(case_vector_job):
    h = case_vector_job
    before = originals(h)
    report = await h.vectors.reconcile_application("absent-job")
    assert report.job_store_present and not report.job_recorded
    assert report.status == "not_recorded" and report.reason_code == "job_not_recorded"
    assert report.automatic_replay_allowed is False and originals(h) == before


async def invoking(h, endpoint):
    claim = await h.jobs.begin(h.payload["task_id"], worker_id="observation-source")
    await h.jobs.prepare_completion_intent(claim, replica_required=False)
    service = handler(h, endpoint)._service
    case = await service._cases.get_case(h.payload["case_id"])
    version = await service._cases.get_version(h.payload["case_version_id"])
    request = CaseEmbeddingRequest.build(service._embedding_text(case, version),
        environment=service._environment(version.test_data), mode_key=case.mode_key, config=endpoint.config)
    return await h.jobs.prepare_provider_operation(claim, request)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["invoking", "unknown", "unavailable"])
async def test_incomplete_operation_is_observed_without_provider_or_owner_actions(case_vector_job, status):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        operation = await invoking(h, endpoint)
        if status != "invoking":
            await h.jobs.record_provider_outcome(operation.model_copy(update={"status": status,
                "completed_at": datetime.now(timezone.utc), "error_type": "FixtureUnobserved"}))
        before = originals(h)
        report = await h.vectors.reconcile_application(operation.task_id)
        assert report.status == ("unavailable" if status == "unavailable" else "unknown")
        assert report.provider_status == status and report.source_status == "verified"
        assert report.physical_row_present is None and report.automatic_replay_allowed is False
        assert originals(h) == before and not endpoint.requests


@pytest.mark.asyncio
async def test_applied_response_is_verified_without_rewriting_originals(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        before = originals(h)
        report = await h.vectors.reconcile_application(h.payload["task_id"])
        assert report.status == "applied" and report.reason_code == "application_verified"
        assert report.source_status == "verified" and report.application_recorded and report.physical_row_verified
        assert report.response_recorded and report.physical_row_present and report.automatic_replay_allowed is False
        assert len(endpoint.requests) == 1 and originals(h) == before


@pytest.mark.asyncio
async def test_matching_vector_without_proof_is_not_adopted(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        _, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record)
        before = originals(h)
        report = await h.vectors.reconcile_application(h.payload["task_id"])
        assert report.status == "unproven" and report.reason_code == "vector_without_application_proof"
        assert report.physical_row_present and not report.physical_row_verified and not report.application_recorded
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["vector", "missing_row", "missing_vector_store", "source", "inactive", "proof_target"])
async def test_drift_and_supersession_remain_distinct_from_original_application(case_vector_job, change):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if change == "vector":
                cur.execute(f"UPDATE {h.vectors._table} SET embedding='[0,1]'::vector")
            elif change == "missing_row":
                cur.execute(f"DELETE FROM {h.vectors._table}")
            elif change == "missing_vector_store":
                cur.execute(f"DROP TABLE {h.vectors._table}")
            elif change == "source":
                cur.execute(f"UPDATE {h.vectors._case_table} SET record=jsonb_set(record,'{{title}}','\"changed source\"')")
            elif change == "inactive":
                cur.execute(f"UPDATE {h.vectors._case_table} SET active_version_id=NULL,record=jsonb_set(record,'{{active_version_id}}','null')")
            else:
                cur.execute(f"UPDATE {h.jobs._table} SET vector_application=jsonb_set(vector_application,'{{vector_table}}','\"other_table\"')")
        before = originals(h)
        report = await h.vectors.reconcile_application(h.payload["task_id"])
        assert report.status == ("superseded" if change == "inactive" else "drifted")
        assert report.reason_code == {"vector": "applied_row_changed", "missing_row": "applied_row_missing",
            "missing_vector_store": "vector_store_missing", "source": "source_changed", "inactive": "source_no_longer_active",
            "proof_target": "application_target_changed"}[change]
        assert report.physical_row_verified == (change in {"source", "inactive"})
        assert report.automatic_replay_allowed is False and originals(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["row", "store"])
async def test_missing_source_does_not_invent_a_replacement(case_vector_job, missing):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await prepared_application(h, endpoint)
        store = h.vectors
        if missing == "row":
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"DELETE FROM {h.vectors._case_table}")
        else:
            settings = h.settings.model_copy(deep=True)
            settings.database.postgres_test_case_table = "case_observe_absent_" + uuid4().hex[:12]
            store = VectorStore(settings)
        before = originals(h)
        report = await store.reconcile_application(h.payload["task_id"])
        assert report.status == "drifted" and report.source_status == "missing"
        assert report.reason_code == ("source_missing" if missing == "row" else "source_store_missing")
        assert report.response_recorded and originals(h) == before


@pytest.mark.asyncio
async def test_read_only_snapshot_does_not_mix_concurrent_vector_change(case_vector_job, monkeypatch):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        read = PostgresEmbeddingJobStore._read_job
        def read_then_change(self, cur, task_id, **kwargs):
            original = read(self, cur, task_id, **kwargs)
            assert not kwargs.get("lock")
            cur.execute("SHOW transaction_read_only")
            assert cur.fetchone()["transaction_read_only"] == "on"
            cur.execute("SHOW transaction_isolation")
            assert cur.fetchone()["transaction_isolation"] == "repeatable read"
            with postgres_connect(h.settings) as conn, conn.cursor() as writer:
                writer.execute(f"UPDATE {h.vectors._table} SET environment='concurrent change'")
            return original
        with monkeypatch.context() as concurrent:
            concurrent.setattr(PostgresEmbeddingJobStore, "_read_job", read_then_change)
            current = await h.vectors.reconcile_application(h.payload["task_id"])
        assert current.status == "applied"
        assert (await h.vectors.reconcile_application(h.payload["task_id"])).status == "drifted"


@pytest.mark.asyncio
async def test_expired_execution_can_be_observed_but_cannot_reapply(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record, execution=execution)
        expire(h)
        before = originals(h)
        assert (await h.vectors.reconcile_application(h.payload["task_id"])).status == "applied"
        with pytest.raises(RuntimeError, match="current original claim"):
            await h.vectors.upsert(record, execution=execution)
        assert originals(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["provider", "application"])
async def test_invalid_original_is_rejected_by_cli_without_private_traceback(case_vector_job, bad):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        column = "provider_operation" if bad == "provider" else "vector_application"
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET {column}=jsonb_set({column},'{{schema_version}}','true')")
        before = originals(h)
        result = await asyncio.to_thread(subprocess.run, [sys.executable, "-m", "src.cli.reconcile_case_embedding",
            "--task-id", h.payload["task_id"]], env=cli_environment(h), capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert result.returncode == 1 and "error_type=ValueError" in result.stderr
        for private in ("Valid login", "must-not-leak", "[1,0]", "Traceback", "request_sha256"):
            assert private not in result.stdout + result.stderr
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_recomputed_row_hash_cannot_bless_a_different_provider_vector(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.vectors._table} SET embedding='[0,1]'::vector")
            cur.execute(f"SELECT to_jsonb(original) AS record FROM {h.vectors._table} original")
            digest = approval_value_hash(cur.fetchone()["record"])
            cur.execute(f"UPDATE {h.jobs._table} SET vector_application=jsonb_set(vector_application,'{{row_sha256}}',%s::jsonb)", (json.dumps(digest),))
        before = originals(h)
        report = await h.vectors.reconcile_application(h.payload["task_id"])
        assert report.status == "drifted" and not report.physical_row_verified
        assert report.reason_code == "applied_row_mismatches_response" and originals(h) == before


@pytest.mark.asyncio
async def test_write_reentry_also_rejects_a_recomputed_proof_for_the_wrong_vector(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record, execution=execution)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.vectors._table} SET embedding='[0,1]'::vector")
            cur.execute(f"SELECT to_jsonb(original) AS record FROM {h.vectors._table} original")
            digest = approval_value_hash(cur.fetchone()["record"])
            cur.execute(f"UPDATE {h.jobs._table} SET vector_application=jsonb_set(vector_application,'{{row_sha256}}',%s::jsonb)", (json.dumps(digest),))
        before = originals(h)
        with pytest.raises(ValueError, match="postimage"):
            await h.vectors.upsert(record, execution=execution)
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_legacy_job_without_receipt_columns_is_observed_without_schema_upgrade(case_vector_job):
    h = case_vector_job
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"ALTER TABLE {h.jobs._table} DROP COLUMN provider_operation, DROP COLUMN vector_application")
        cur.execute(f"UPDATE {h.jobs._table} SET status='failed',attempts=1,last_error_type='LegacyFailure'")
    before = originals(h)
    report = await h.vectors.reconcile_application(h.payload["task_id"])
    assert report.job_status == "failed" and report.status == "not_recorded"
    assert report.reason_code == "provider_not_recorded" and report.automatic_replay_allowed is False
    assert originals(h) == before
    assert "provider_operation" not in before[h.jobs._table][0]["record"]
    assert "vector_application" not in before[h.jobs._table][0]["record"]
