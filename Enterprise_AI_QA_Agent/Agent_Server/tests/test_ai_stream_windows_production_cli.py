"""Original main/CLIs/App consume frozen per-window success and missing samples."""
import pytest

from src.runtime.framework_release_archive import restore_release
from tests.test_framework_release_binding import current_source_release
from tests.test_ai_stream_production_cli import pytestmark
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_main,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("minimum,status", [(1, "passed"), (3, "blocked")])
async def test_windows_use_original_main_cli_assessment_and_report_app(tmp_path, current_source_release, minimum, status):
    store, reference = current_source_release
    source = tmp_path / "r"
    restore_release(store, reference, source)
    await run_main(tmp_path, (store, source, reference), "approved", "openai_chat_completions",
        frozen_sla={"schema_version": 1, "min_samples_per_stage": 1, "max_error_rate": 0,
            "window_seconds": 60, "min_samples_per_window": minimum},
        expected_formal_status=status, sla_receipt_mode="omitted")
