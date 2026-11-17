"""Current-source snapshot, original main/CLIs/App; controlled local replies."""
import pytest

from src.runtime.framework_release_archive import restore_release
from tests.test_framework_release_binding import current_source_release
from tests.test_ai_stream_production_cli import pytestmark
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_main,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("expected", ["passed", "failed"])
async def test_frozen_ai_sla_uses_original_main_cli_assessment_and_report_app(tmp_path, current_source_release, expected):
    store, reference = current_source_release
    source = tmp_path / "r"
    restore_release(store, reference, source)
    # The original preflight verifies current production src against this
    # isolated snapshot. It is not a published repository commit or new venv.
    await run_main(tmp_path, (store, source, reference), "approved", "openai_chat_completions",
        frozen_sla={"schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0,
            "max_ttft_p95_ms": 60_000 if expected == "passed" else 0}, expected_formal_status=expected,
        sla_receipt_mode="omitted" if expected == "passed" else "semantic_pass")
