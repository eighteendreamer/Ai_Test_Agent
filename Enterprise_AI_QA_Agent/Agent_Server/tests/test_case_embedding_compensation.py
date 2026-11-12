"""Apply an original saved case response without replaying its provider or job."""
from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from datetime import datetime, timezone
import multiprocessing
from threading import Event

import pytest

from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore as VectorStore
from src.runtime.postgres_embedding_job_store import PostgresEmbeddingJobStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import QueuedTask
from src.core.config import Settings
from tests.test_case_embedding_application import case_vector_job, prepared_application, vector_rows, handler
from tests.test_case_embedding_reconciliation import originals, cli_environment
from tests.test_embedding_job_recovery import embedding_job, expire, row as job_row
from tests.test_case_embedding_reconciliation import invoking
from tests.test_embedding_sdk_attempts import embedding_endpoint


@pytest.mark.asyncio
async def test_explicit_compensation_applies_original_response_without_resetting_job(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        expire(h)
        assert await h.jobs.begin(execution.claim.task_id, worker_id="observer") is None
        before = originals(h)
        assert before[h.vectors._table] == []
        assert await h.vectors.apply_saved_response(execution.claim.task_id) == 1
        job = await h.jobs.get(execution.claim.task_id)
        assert job.vector_application is not None and job.status == "recovery_required"
        after = originals(h)
        assert after[h.vectors._case_table] == before[h.vectors._case_table]
        assert after[h.vectors._version_table] == before[h.vectors._version_table]
        assert {k: v for k, v in before[h.jobs._table][0]["record"].items() if k != "vector_application"} == {
            k: v for k, v in after[h.jobs._table][0]["record"].items() if k != "vector_application"}
        assert await VectorStore(h.settings).apply_saved_response(execution.claim.task_id) == 0
        assert originals(h) == after and len(endpoint.requests) == 1
        assert (await h.vectors.reconcile_application(execution.claim.task_id)).status == "applied"


@pytest.mark.asyncio
async def test_independent_cli_defaults_to_preview_and_executes_without_model_or_redis(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        before = originals(h)
        command = [sys.executable, "-m", "src.cli.apply_case_embedding_receipt", "--task-id", execution.claim.task_id]
        preview = await asyncio.to_thread(subprocess.run, command, env=cli_environment(h), capture_output=True,
            text=True, encoding="utf-8", timeout=30)
        assert preview.returncode == 0, (preview.stdout, preview.stderr)
        report = json.loads(preview.stdout)
        assert report["execute"] is False and report["updated"] == 0
        assert report["observation"]["status"] == "response_saved" and originals(h) == before
        execute = await asyncio.to_thread(subprocess.run, command + ["--execute"], env=cli_environment(h),
            capture_output=True, text=True, encoding="utf-8", timeout=30)
        assert execute.returncode == 0, (execute.stdout, execute.stderr)
        report = json.loads(execute.stdout)
        assert report["execute"] is True and report["updated"] == 1 and report["observation"]["status"] == "applied"
        for private in ("Valid login", "must-not-leak", "fixture-local-http-only", "vectors", "invocation_id", "[1,0]"):
            assert private not in preview.stdout + preview.stderr + execute.stdout + execute.stderr
        assert len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_current_owner_retains_write_rights_and_maintenance_cannot_overlap(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        before = originals(h)
        with pytest.raises(RuntimeError, match="active or changed original owner"):
            await h.vectors.apply_saved_response(execution.claim.task_id)
        assert originals(h) == before
        assert await h.vectors.upsert(record, execution=execution) == 1
        with pytest.raises(RuntimeError, match="active or changed original owner"):
            await h.vectors.apply_saved_response(execution.claim.task_id)
        expire(h)
        before = originals(h)
        assert await h.vectors.apply_saved_response(execution.claim.task_id) == 0
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_completed_job_can_only_verify_the_original_applied_row(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        await handler(h, endpoint)(QueuedTask("1-0", h.payload))
        before = originals(h)
        assert await h.vectors.apply_saved_response(h.payload["task_id"]) == 0
        assert originals(h) == before and len(endpoint.requests) == 1
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET vector_application=NULL")
        before = originals(h)
        with pytest.raises(RuntimeError, match="interrupted application authority"):
            await h.vectors.apply_saved_response(h.payload["task_id"])
        assert originals(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["invoking", "unknown", "unavailable", "unrecorded"])
async def test_incomplete_or_unrecorded_provider_outcome_never_gains_compensation(case_vector_job, status):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        if status != "unrecorded":
            operation = await invoking(h, endpoint)
            if status != "invoking":
                await h.jobs.record_provider_outcome(operation.model_copy(update={"status": status,
                    "completed_at": datetime.now(timezone.utc), "error_type": "FixtureUnknown"}))
            expire(h)
        before = originals(h)
        with pytest.raises(ValueError, match="not recorded or completed"):
            await h.vectors.apply_saved_response(h.payload["task_id"])
        assert originals(h) == before and not endpoint.requests


@pytest.mark.asyncio
async def test_matching_but_unproven_vector_is_not_adopted_or_overwritten(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        await h.vectors.upsert(record)
        expire(h)
        before = originals(h)
        with pytest.raises(ValueError, match="cannot adopt"):
            await h.vectors.apply_saved_response(execution.claim.task_id)
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["source", "inactive", "vector", "proof_target"])
async def test_compensation_rejects_source_or_applied_proof_drift(case_vector_job, change):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, record = await prepared_application(h, endpoint)
        if change in {"vector", "proof_target"}:
            await h.vectors.upsert(record, execution=execution)
        expire(h)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            if change == "source":
                cur.execute(f"UPDATE {h.vectors._case_table} SET record=jsonb_set(record,'{{title}}','\"different source\"')")
            elif change == "inactive":
                cur.execute(f"UPDATE {h.vectors._case_table} SET active_version_id=NULL,record=jsonb_set(record,'{{active_version_id}}','null')")
            elif change == "vector":
                cur.execute(f"UPDATE {h.vectors._table} SET embedding='[0,1]'::vector")
            else:
                cur.execute(f"UPDATE {h.jobs._table} SET vector_application=jsonb_set(vector_application,'{{vector_table}}','\"other_table\"')")
        before = originals(h)
        with pytest.raises(ValueError):
            await h.vectors.apply_saved_response(execution.claim.task_id)
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_concurrent_maintenance_uses_one_original_upsert_and_proof(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        stores = [VectorStore(h.settings) for _ in range(3)]
        results = await asyncio.gather(*(store.apply_saved_response(execution.claim.task_id) for store in stores))
        assert sorted(results) == [0, 0, 1] and len(vector_rows(h)) == 1
        assert len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["before_proof", "commit_ack"])
async def test_maintenance_transaction_and_ack_failure_keep_original_job(case_vector_job, window, monkeypatch):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        before = originals(h)
        if window == "before_proof":
            def interrupt(*_args, **_kwargs):
                raise ConnectionError("injected compensation proof failure")
            monkeypatch.setattr(h.vectors._application, "record_applied", interrupt)
        else:
            upsert = h.vectors._upsert_sync
            def interrupt(*args, **kwargs):
                upsert(*args, **kwargs)
                raise ConnectionError("injected compensation ACK failure")
            monkeypatch.setattr(h.vectors, "_upsert_sync", interrupt)
        with pytest.raises(ConnectionError):
            await h.vectors.apply_saved_response(execution.claim.task_id)
        if window == "before_proof":
            assert originals(h) == before
        else:
            assert len(vector_rows(h)) == 1
            assert (await h.jobs.get(execution.claim.task_id)).vector_application is not None
        assert await VectorStore(h.settings).apply_saved_response(execution.claim.task_id) == (1 if window == "before_proof" else 0)
        assert len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["lease", "status", "response"])
async def test_authority_is_rechecked_after_preflight_read(case_vector_job, change, monkeypatch):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        read = PostgresEmbeddingJobStore.get
        async def change_after_original(self, task_id):
            original = await read(self, task_id)
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                if change == "lease":
                    cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()+interval '1 hour'")
                elif change == "status":
                    cur.execute(f"UPDATE {h.jobs._table} SET status='completed'")
                else:
                    cur.execute(f"UPDATE {h.jobs._table} SET provider_operation=jsonb_set(provider_operation,'{{response,vectors}}','[[0,1]]')")
            return original
        with monkeypatch.context() as race:
            race.setattr(PostgresEmbeddingJobStore, "get", change_after_original)
            with pytest.raises((RuntimeError, ValueError)):
                await h.vectors.apply_saved_response(execution.claim.task_id)
        assert vector_rows(h) == [] and len(endpoint.requests) == 1


def compensation_process(settings_data, task_id, window, entered):
    async def run():
        store = VectorStore(Settings.model_validate(settings_data))
        if window == "sql_before_proof":
            def wait(*_args):
                entered.set()
                import threading
                threading.Event().wait()
            store._application.record_applied = wait
        else:
            upsert = store.upsert
            async def committed(*args, **kwargs):
                await upsert(*args, **kwargs)
                entered.set()
                await asyncio.Event().wait()
            store.upsert = committed
        await store.apply_saved_response(task_id)
    asyncio.run(run())


@pytest.mark.asyncio
@pytest.mark.parametrize("window", ["sql_before_proof", "committed"])
async def test_independent_compensator_kill_preserves_atomic_result_without_provider(case_vector_job, window):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        before = job_row(h)
        ctx = multiprocessing.get_context("spawn")
        entered = ctx.Event()
        process = ctx.Process(target=compensation_process, args=(h.settings.model_dump(mode="json"), execution.claim.task_id, window, entered))
        process.start()
        try:
            assert await asyncio.to_thread(entered.wait, 25), f"compensator missed {window}; exit={process.exitcode}"
        finally:
            if process.is_alive():
                process.terminate()
            await asyncio.to_thread(process.join, 10)
        assert not process.is_alive()
        assert len(vector_rows(h)) == (1 if window == "committed" else 0)
        current = job_row(h)
        assert {key: value for key, value in current.items() if key != "vector_application"} == {
            key: value for key, value in before.items() if key != "vector_application"}
        assert await VectorStore(h.settings).apply_saved_response(execution.claim.task_id) == (0 if window == "committed" else 1)
        after = originals(h)
        assert await h.vectors.apply_saved_response(execution.claim.task_id) == 0
        assert originals(h) == after and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_changed_job_attempt_is_not_authorized_by_an_older_provider_response(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET attempts=attempts+1")
        before = originals(h)
        with pytest.raises(ValueError, match="original invocation"):
            await h.vectors.apply_saved_response(execution.claim.task_id)
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["lease", "response"])
async def test_final_transaction_predicate_rejects_changed_authority_and_rolls_back(case_vector_job, change, monkeypatch):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        before = originals(h)
        applied = h.vectors._application.record_applied
        def change_before_commit(cur, *args):
            if change == "lease":
                cur.execute(f"UPDATE {h.jobs._table} SET lease_expires_at=clock_timestamp()+interval '1 hour'")
            else:
                cur.execute(f"UPDATE {h.jobs._table} SET provider_operation=jsonb_set(provider_operation,'{{response,vectors}}','[[0,1]]')")
            return applied(cur, *args)
        monkeypatch.setattr(h.vectors._application, "record_applied", change_before_commit)
        with pytest.raises(RuntimeError, match="before vector commit"):
            await h.vectors.apply_saved_response(execution.claim.task_id)
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["failed", "superseded", "retryable"])
async def test_unproven_job_phase_cannot_be_reset_by_compensation(case_vector_job, status):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"UPDATE {h.jobs._table} SET status=%s, recovery_phase=NULL", (status,))
        before = originals(h)
        with pytest.raises(RuntimeError, match="interrupted application authority"):
            await h.vectors.apply_saved_response(execution.claim.task_id)
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_unsafe_execute_cli_reports_safe_error_and_preserves_originals(case_vector_job):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        before = originals(h)
        command = [sys.executable, "-m", "src.cli.apply_case_embedding_receipt", "--task-id", execution.claim.task_id, "--execute"]
        result = await asyncio.to_thread(subprocess.run, command, env=cli_environment(h), capture_output=True,
            text=True, encoding="utf-8", timeout=30)
        assert result.returncode == 1 and "error_type=RuntimeError" in result.stderr
        assert "Traceback" not in result.stderr and "Valid login" not in result.stderr
        assert originals(h) == before and len(endpoint.requests) == 1


@pytest.mark.asyncio
async def test_compensation_log_identifies_the_original_job_without_private_material(case_vector_job, caplog):
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        with caplog.at_level("INFO"):
            assert await h.vectors.apply_saved_response(execution.claim.task_id) == 1
        record = next(value for value in caplog.records if value.message == "case_embedding_saved_response_applied")
        ContextFilter().filter(record)
        rendered = ContextFormatter(LOG_FORMAT).format(record)
        details = json.loads(rendered.split(" diagnostics=", 1)[1])
        assert details["task_id"] == execution.claim.task_id and details["inserted_count"] == 1
        assert details["automatic_replay"] is False
        for private in ("Valid login", "must-not-leak", "fixture-local-http-only", "[1.0, 0.0]", "invocation_id"):
            assert private not in rendered


@pytest.mark.asyncio
async def test_cancelled_waiter_reports_unconfirmed_sql_then_reconciles_committed_proof(case_vector_job, caplog, monkeypatch):
    h = case_vector_job
    with embedding_endpoint("openai", outcome=200) as endpoint:
        execution, _ = await prepared_application(h, endpoint)
        expire(h)
        entered, release, finished = Event(), Event(), Event()
        apply_proof, upsert = h.vectors._application.record_applied, h.vectors._upsert_sync
        def blocked(cur, *args):
            entered.set()
            assert release.wait(15), "test did not release the SQL writer"
            return apply_proof(cur, *args)
        def completed(*args, **kwargs):
            try:
                return upsert(*args, **kwargs)
            finally:
                finished.set()
        monkeypatch.setattr(h.vectors._application, "record_applied", blocked)
        monkeypatch.setattr(h.vectors, "_upsert_sync", completed)
        pending = asyncio.create_task(h.vectors.apply_saved_response(execution.claim.task_id))
        try:
            assert await asyncio.to_thread(entered.wait, 10)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert any(value.message == "case_embedding_saved_response_unconfirmed" and value.error_type == "CancelledError"
                for value in caplog.records), "cancelled waiter did not retain an unconfirmed application diagnostic"
        finally:
            release.set()
            assert await asyncio.to_thread(finished.wait, 10)
        assert (await h.vectors.reconcile_application(execution.claim.task_id)).status == "applied"
        before = originals(h)
        assert await VectorStore(h.settings).apply_saved_response(execution.claim.task_id) == 0
        assert originals(h) == before and len(endpoint.requests) == 1
