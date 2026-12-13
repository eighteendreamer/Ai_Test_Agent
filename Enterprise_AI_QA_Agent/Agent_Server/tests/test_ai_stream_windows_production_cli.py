"""Original main/CLIs/App consume frozen per-window success and missing samples."""
from contextlib import asynccontextmanager
import json

import pytest
from redis.asyncio import Redis

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_database_backup_inventory import capture_database_backup_inventory
from src.runtime.framework_release_archive import restore_release
from tests.framework_manifest_trial import remove_trial_redis_state
from tests.test_execution_worker_cli import isolated_runtime
from tests.test_framework_release_binding import current_source_release
from tests.test_ai_stream_production_cli import committed_sdk_release, pytestmark
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_main,
)


@asynccontextmanager
async def observed_runtime(directory):
    async with isolated_runtime(directory) as runtime:
        settings, processes, *_ = runtime
        try:
            yield runtime
            job = json.loads((directory / "sdk-main-result.json").read_bytes())["job"]
            output = job["output_payload"]
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT verdict, metrics_json FROM {settings.database.postgres_perf_runs_table} "
                    "WHERE run_id=%s", (job["id"],))
                saved, = cur.fetchall()
                assert saved["verdict"] == output["verdict"] and saved["metrics_json"] == output["metrics"]
        finally:
            await processes.close()
            facts = await capture_database_backup_inventory(settings)
            async with Redis.from_url(settings.database.redis_url) as client:
                removed = await remove_trial_redis_state(client, settings, facts.session_ids)
            (directory / "window-cleanup.json").write_text(json.dumps({
                "sessions": len(facts.session_ids), "removed": removed}), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("minimum,status", [(1, "passed"), (3, "blocked")])
async def test_windows_use_original_main_cli_assessment_and_report_app(tmp_path, current_source_release, minimum, status):
    store, reference = current_source_release
    source = tmp_path / "r"
    restore_release(store, reference, source)
    await run_main(tmp_path, (store, source, reference), "approved", "openai_chat_completions",
        frozen_sla={"schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0,
            "window_seconds": 60, "min_samples_per_window": minimum},
        expected_formal_status=status, sla_receipt_mode="omitted", runtime_factory=observed_runtime)


@pytest.mark.asyncio
async def test_mixed_text_sla_stays_blocked_after_cli_ack_and_browser_history(tmp_path, committed_sdk_release):
    await run_main(tmp_path, committed_sdk_release, "approved", "openai_chat_completions",
        frozen_sla={"schema_version": 1, "min_samples_per_stage": 2, "max_ttft_p95_ms": 60_000,
            "max_ttft_p99_ms": 60_000, "window_seconds": 60, "min_samples_per_window": 2},
        expected_formal_status="blocked", sla_receipt_mode="omitted", runtime_factory=observed_runtime,
        serial_texts=("fixture answer", ""))
    result = json.loads((tmp_path / "sdk-main-result.json").read_bytes())
    job = result["job"]
    output = job["output_payload"]
    assert result["provider_requests"] == 7 and len(result["ledger"]) == 6
    assert job["status"] == "completed" and output["verdict"] == "inconclusive"
    assert output["sla_result"]["missing_metrics"] == [
        "ai_stream.stages.0.ttft_ms.count", "ai_stream.stages.0.windows.0.ttft_ms.count"]
    stages = output["metrics"]["ai_stream_load"]["stages"]
    assert [stage["ai_stream"]["ttft_ms"]["count"] for stage in stages] == [1, 2]
    assert [stage["ai_stream"]["completed_output_tokens"] for stage in stages] == [6, 6]
