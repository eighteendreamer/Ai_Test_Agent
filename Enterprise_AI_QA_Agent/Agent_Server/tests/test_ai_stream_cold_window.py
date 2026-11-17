"""Original §513 failure stays inconclusive; total stage success cannot erase it."""
import json
from pathlib import Path

from src.application.performance.engine_adapter import RawMetrics
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser


def test_captured_first_settlement_after_two_seconds_cannot_pass_its_empty_window():
    fixture = json.loads((Path(__file__).parent / "fixtures/ai_stream_cold_window_513.json").read_text(encoding="utf-8"))
    report = PerfReportBuilder().build_ai_stream_load(PerfResultParser().parse(RawMetrics(**fixture["raw_metrics"])),
        run_id="captured-cold-window")
    load = report.metrics.ai_stream_load
    assert load["status"] == "completed" and load["attempted_sample_count"] == 38
    first = load["stages"][0]
    assert first["ai_stream"]["status"] == "complete"
    assert first["sample_timings"][0]["completed_ms"] > 2000
    assert first["windows"][0]["ai_stream"]["sample_count"] == 0
    assert first["windows"][1]["ai_stream"]["sample_count"] == 1
    assert report.verdict == "inconclusive" and report.sla_result.passed is None
    assert report.sla_result.violations == []
    assert report.sla_result.missing_metrics == [
        "ai_stream.stages.0.windows.0.measured_complete_count",
        "ai_stream.stages.0.windows.0.measurements",
        "ai_stream.stages.0.windows.0.error_rate"]
