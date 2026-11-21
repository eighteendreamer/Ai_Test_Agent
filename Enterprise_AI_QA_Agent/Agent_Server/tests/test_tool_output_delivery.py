"""Captured native return and post-upload output retain distinct proof scopes."""
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from src.application.runtime.tool_job_service import ToolJobService
from src.core.config import get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.runtime.tool_job_store import InMemoryToolJobStore
from src.schemas.tool_job import ToolJobRecord, ToolJobStatus
from tests.test_live_postgres_concurrency import _drop_tables


LIVE = pytest.mark.skipif(os.getenv("RUN_LIVE_POSTGRES_TESTS") != "1",
    reason="requires existing PostgreSQL and fixture-owned ToolJob tables")


def sample():
    return json.loads((Path(__file__).parent / "fixtures/compatibility/native_browser_artifact_delivery.json")
        .read_text(encoding="utf-8"))


@asynccontextmanager
async def store_for(kind):
    if kind == "memory":
        yield InMemoryToolJobStore()
        return
    settings = get_settings().model_copy(deep=True)
    suffix = uuid4().hex[:12]
    tables = [f"delivery_artifact_{suffix}", f"delivery_job_{suffix}"]
    settings.database.postgres_tool_artifact_table, settings.database.postgres_tool_job_table = tables
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        for table in tables:
            cur.execute("SELECT to_regclass(%s) AS present", (table,))
            assert cur.fetchone()["present"] is None
    store = PostgresToolJobStore(settings)
    try:
        await store.initialize()
        yield store
    finally:
        _drop_tables(settings, tables)


async def recorded_delivery(store):
    data = sample()
    captured = ToolJobRecord.model_validate(data["job"])
    jobs = ToolJobService(store)
    original = captured.model_copy(deep=True, update={"status": ToolJobStatus.queued, "started_at": None,
        "completed_at": None, "artifact_count": 0, "output_payload": {},
        "metadata": {key: value for key, value in captured.metadata.items()
            if key not in {"tool_output_observation", "tool_output_delivery"}}})
    await store.save_job(original)
    await jobs.mark_running(original)
    observed = await jobs.observe_output(original.id, status="completed", output_payload=data["returned_output"])
    finished = await jobs.finish_output_processing(original.id, status=ToolJobStatus.completed,
        output_payload=captured.output_payload, summary=captured.summary, artifacts=captured.output_payload["artifacts"])
    return jobs, observed, finished


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", pytest.param("postgres", marks=LIVE)])
async def test_captured_uploaded_browser_output_retains_original_return_and_valid_delivery(kind):
    data = sample()
    assert ToolJobService._output_hash(data["returned_output"]) == data["job"]["metadata"]["tool_output_observation"]["output_hash"]
    assert ToolJobService._output_hash(data["job"]["output_payload"]) != data["job"]["metadata"]["tool_output_observation"]["output_hash"]
    async with store_for(kind) as store:
        jobs, observed, finished = await recorded_delivery(store)
        fresh = ToolJobService(PostgresToolJobStore(store._settings) if kind == "postgres" else store)
        reread = await fresh.get_job(finished.id)
        assert reread.output_payload == data["job"]["output_payload"]
        assert reread.metadata["tool_output_observation"] == observed.metadata["tool_output_observation"]
        assert fresh._output_observation(reread) == jobs._output_observation(observed)
        assert reread.metadata["tool_output_delivery"]["scope"] == "tool_output_delivery_only"
        assert reread.metadata["tool_output_delivery"]["execution_authority"] is False
        assert reread.artifact_count == 6


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["payload", "observation", "receipt-sha", "version", "scope", "authority",
    "tool_job_id", "session_id", "turn_id", "call_id", "tool_key", "status", "artifact_count",
    "source_output_sha256", "source_observation_sha256", "output_sha256", "missing", "missing-original",
    "boolean-count"])
async def test_delivery_proof_cannot_hide_output_source_or_scope_drift(drift):
    from src.runtime.tool_output_delivery import tool_output_hash
    jobs, _observed, finished = await recorded_delivery(InMemoryToolJobStore())
    changed = finished.model_copy(deep=True)
    receipt = changed.metadata["tool_output_delivery"]
    if drift == "payload":
        changed.output_payload["task_result"]["observations"][0]["actual"] = 9000
    elif drift == "observation":
        changed.metadata["tool_output_observation"]["observed_at"] = "2026-01-01T00:00:00"
    elif drift == "receipt-sha":
        receipt["sha256"] = "0" * 64
    elif drift == "missing":
        changed.metadata.pop("tool_output_delivery")
    elif drift == "missing-original":
        changed.metadata.pop("tool_output_observation")
    elif drift == "authority":
        receipt["execution_authority"] = True
    elif drift == "artifact_count":
        receipt["artifact_count"] += 1
    elif drift == "boolean-count":
        receipt["artifact_count"] = True
    elif drift == "status":
        receipt["status"] = "partial"
    elif drift.endswith("sha256"):
        receipt[drift] = "0" * 64
    else:
        receipt[drift] = "unrelated"
    if drift not in {"receipt-sha", "missing", "missing-original"}:
        receipt["sha256"] = tool_output_hash({key: value for key, value in receipt.items() if key != "sha256"})
    with pytest.raises(ValueError):
        jobs._output_observation(changed)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", pytest.param("postgres", marks=LIVE)])
async def test_interrupted_delivery_preserves_the_original_return_and_validates_its_own_projection(kind):
    data = sample()
    async with store_for(kind) as store:
        original = ToolJobRecord.model_validate(data["job"])
        original.status, original.started_at = ToolJobStatus.queued, None
        original.output_payload = {}
        original.metadata.pop("tool_output_observation")
        jobs = ToolJobService(store)
        await store.save_job(original)
        await jobs.mark_running(original)
        observed = await jobs.observe_output(original.id, status="completed", output_payload=data["returned_output"])
        recovered = await jobs.recover_observed_output(original.id, reason="Actual source captured before artifact delivery")
        assert recovered.status == ToolJobStatus.partial
        assert recovered.output_payload["output_delivery"]["status"] == "interrupted"
        assert recovered.metadata["tool_output_observation"] == observed.metadata["tool_output_observation"]
        assert jobs._output_observation(recovered) == jobs._output_observation(observed)
        assert await jobs.recover_observed_output(original.id, reason="repeat") == recovered


def test_legacy_unchanged_output_stays_readable_but_old_transformed_sample_is_not_upgraded():
    data = sample()
    captured = ToolJobRecord.model_validate(data["job"])
    jobs = ToolJobService(InMemoryToolJobStore())
    with pytest.raises(ValueError, match="no longer matches"):
        jobs._output_observation(captured)
    captured.output_payload = data["returned_output"]
    assert jobs._output_observation(captured).output_hash == data["job"]["metadata"]["tool_output_observation"]["output_hash"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", pytest.param("postgres", marks=LIVE)])
async def test_delivery_commit_lost_ack_retains_both_proofs_and_terminal_replay(kind, monkeypatch):
    data = sample()
    async with store_for(kind) as store:
        commit = store.settle_job_output
        async def lose_ack(*args, **kwargs):
            await commit(*args, **kwargs)
            raise RuntimeError("controlled lost delivery commit acknowledgement")
        monkeypatch.setattr(store, "settle_job_output", lose_ack)
        with pytest.raises(RuntimeError, match="lost delivery commit"):
            await recorded_delivery(store)
        fresh = ToolJobService(PostgresToolJobStore(store._settings) if kind == "postgres" else store)
        saved = await fresh.get_job(data["job"]["id"])
        assert saved.status == ToolJobStatus.completed and saved.artifact_count == 6
        original = fresh._output_observation(saved)
        assert original.output_hash == data["job"]["metadata"]["tool_output_observation"]["output_hash"]
        before = saved.model_copy(deep=True)
        assert await fresh.recover_observed_output(saved.id, reason="Repeated original delivery") == before
        assert await fresh.get_job(saved.id) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["memory", pytest.param("postgres", marks=LIVE)])
async def test_stale_delivery_cannot_add_a_proof_or_replace_a_cancelled_original(kind):
    data = sample()
    async with store_for(kind) as store:
        original = ToolJobRecord.model_validate(data["job"])
        original.status = ToolJobStatus.cancelled
        original.output_payload = data["returned_output"]
        await store.save_job(original)
        before = (await store.get_job(original.id)).model_copy(deep=True)
        result = await store.settle_job_output(original.id, expected_output=original.output_payload,
            expected_observation=original.metadata["tool_output_observation"],
            output_payload=data["job"]["output_payload"], status=ToolJobStatus.completed,
            summary="Stale transformed result", error_message=None, artifact_count=6)
        assert result is None
        assert await store.get_job(original.id) == before
        assert "tool_output_delivery" not in before.metadata
