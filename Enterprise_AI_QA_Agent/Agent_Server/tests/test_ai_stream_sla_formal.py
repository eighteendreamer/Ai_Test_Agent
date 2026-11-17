"""Reviewed AI criteria reach original dual owners, Assessment and settlement."""
import pytest

from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import live
from tests.test_ai_stream_controlled_case import (
    test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
)
from tests.test_framework_chat_models import TRANSPORTS


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("expected", ["pass", "fail"])
async def test_frozen_ai_sla_drives_original_formal_result_and_duplicate_ack(formal_harness, tmp_path, expected, transport):
    await run_formal(formal_harness, tmp_path, transport, "approved",
        frozen_sla={"schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0,
            "max_ttft_p95_ms": 60_000 if expected == "pass" else 0}, expected_report_verdict=expected)


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_mode", ["omitted", "semantic_pass"])
async def test_original_sla_failure_cannot_be_hidden_by_model_receipt(formal_harness, tmp_path, receipt_mode):
    async def verify_consumer(p):
        from src.application.documents.requirement_execution_checks import body_checks
        from src.infrastructure.postgres_runtime import postgres_connect
        from src.runtime.postgres_requirement_store import PostgresRequirementStore
        run = await p.formal.store.get_run(p.formal.item.run_id)
        result, = run.results
        verification, = result.actual["verification_results"]
        checks = body_checks(result, "target", p.formal.project.id)
        index, check = next((index, check) for (identity, index), check in checks.items()
            if identity == verification["id"] and check["method"] == "server_sla")
        store = PostgresRequirementStore(p.h.settings).execution
        with postgres_connect(p.h.settings) as conn, conn.cursor() as cur:
            sources = store._tools(cur, p.formal.project.id, result, verification["id"], check, fixed=p.formal.version)
        assert len(sources) == 1 and sources[0]["job_id"] == p.job.id and check["status"] == "failed"
    await run_formal(formal_harness, tmp_path, "openai_chat_completions", "approved",
        frozen_sla={"schema_version": 1, "min_samples_per_stage": 1, "max_ttft_p95_ms": 0},
        expected_report_verdict="fail", sla_receipt_mode=receipt_mode, after_approved=verify_consumer)
