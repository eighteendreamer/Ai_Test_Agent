"""Clock evidence uses captured failures; it never authorizes lease recovery."""
from copy import deepcopy
from datetime import datetime, timedelta
import io
import json
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
FIXTURE = Path(__file__).parent / "fixtures" / "runtime_clock_jump.json"


def originals():
    return json.loads(FIXTURE.read_text(encoding="utf-8"))["records"]


def test_captured_shared_clock_jump_is_visible_for_both_services():
    from src.runtime.runtime_clock_observations import summarize_clock_observations

    records = originals()
    saved = deepcopy(records)
    report = summarize_clock_observations(records)

    assert report["scope"] == "read_only_clock_observations"
    assert report["sample_count"] == 2 and report["compared_intervals"] == 1
    assert {row["service"] for row in report["anomalies"]} == {"redis", "postgres"}
    assert all(row["direction"] == "forward" and row["excess_ns"] > 1_600_000_000
        for row in report["anomalies"])
    assert records == saved
    assert report["anomalies"][0]["server_delta_ns"] == 1_752_974_000
    assert report["anomalies"][1]["server_delta_ns"] == 1_752_666_000


def test_network_uncertainty_is_bounded_by_complete_observation_intervals():
    from src.runtime.runtime_clock_observations import summarize_clock_observations

    records = originals()
    records[0].update(start_steady_ns=0, end_steady_ns=1_000_000_000)
    records[1].update(start_steady_ns=1_100_000_000, end_steady_ns=2_000_000_000)

    assert summarize_clock_observations(records)["anomalies"] == []


def test_backward_service_clock_is_reported_without_reordering_originals():
    from src.runtime.runtime_clock_observations import summarize_clock_observations

    records = originals()
    records[1]["redis_time"] = [records[0]["redis_time"][0] - 1, records[0]["redis_time"][1]]
    records[1]["postgres_time"] = (
        datetime.fromisoformat(records[0]["postgres_time"]) - timedelta(seconds=1)).isoformat()
    saved = deepcopy(records)

    report = summarize_clock_observations(records)

    assert len(report["anomalies"]) == 2
    assert all(row["direction"] == "backward" for row in report["anomalies"])
    assert records == saved


@pytest.mark.parametrize("count", [0, 1])
def test_insufficient_observations_report_no_comparison_instead_of_clock_health(count):
    from src.runtime.runtime_clock_observations import summarize_clock_observations

    report = summarize_clock_observations(originals()[:count])

    assert report["sample_count"] == count and report["compared_intervals"] == 0
    assert report["scope"] == "read_only_clock_observations"
    assert "healthy" not in report and report["anomalies"] == []


@pytest.mark.parametrize("change", [
    {"start_steady_ns": True}, {"end_steady_ns": -1},
    {"redis_time": [1795268243, 1_000_000]},
    {"postgres_time": "2026-11-21T13:37:23"},
])
def test_invalid_observations_are_visible_errors(change):
    from src.runtime.runtime_clock_observations import summarize_clock_observations

    records = originals()
    records[0].update(change)
    with pytest.raises(ValueError):
        summarize_clock_observations(records)


@pytest.mark.parametrize("tolerance", [-1, float("nan"), float("inf"), True])
def test_invalid_tolerance_cannot_produce_an_empty_anomaly_report(tolerance):
    from src.runtime.runtime_clock_observations import summarize_clock_observations

    with pytest.raises(ValueError):
        summarize_clock_observations(originals(), tolerance_ms=tolerance)


def test_out_of_order_samples_are_not_silently_sorted():
    from src.runtime.runtime_clock_observations import summarize_clock_observations

    with pytest.raises(ValueError, match="out of order"):
        summarize_clock_observations(originals()[::-1])


def test_host_wall_clock_adjustment_is_not_reported_as_service_clock_jump():
    from src.runtime.runtime_clock_observations import summarize_clock_observations

    records = originals()
    records[0].update(start_steady_ns=0, end_steady_ns=1_000_000)
    records[1].update(start_steady_ns=50_000_000, end_steady_ns=51_000_000,
        host_ns=records[0]["host_ns"] + 60_000_000_000)
    records[1]["redis_time"] = [records[0]["redis_time"][0], records[0]["redis_time"][1] + 50_000]
    records[1]["postgres_time"] = (
        datetime.fromisoformat(records[0]["postgres_time"]) + timedelta(milliseconds=50)).isoformat()

    assert summarize_clock_observations(records)["anomalies"] == []


def test_sampling_is_read_only_and_retains_partial_output_on_service_failure():
    from src.runtime.runtime_clock_observations import sample_runtime_clocks

    original = originals()[0]
    class Redis:
        calls = 0
        def time(self):
            self.calls += 1
            if self.calls == 2:
                raise RuntimeError("private service error")
            return original["redis_time"]

    class Cursor:
        statements = []
        def execute(self, statement):
            self.statements.append(statement)
        def fetchone(self):
            return {"observed_at": datetime.fromisoformat(original["postgres_time"])}

    redis, cursor, output = Redis(), Cursor(), io.StringIO()
    with pytest.raises(RuntimeError, match="private service error"):
        sample_runtime_clocks(redis, cursor, output, duration_seconds=1, interval_seconds=.001)

    row, = [json.loads(line) for line in output.getvalue().splitlines()]
    assert row["redis_time"] == original["redis_time"] and row["postgres_time"] == original["postgres_time"]
    assert row["start_steady_ns"] <= row["end_steady_ns"]
    assert cursor.statements == ["SET TRANSACTION READ ONLY", "SELECT clock_timestamp() AS observed_at"]


@pytest.mark.parametrize("existing", ["raw", "summary"])
def test_cli_existing_output_is_preserved_before_connecting_to_any_service(tmp_path, existing):
    original = tmp_path / "observations.jsonl"
    preserved = original if existing == "raw" else original.with_suffix(".summary.json")
    preserved.write_text("private original evidence", encoding="utf-8")

    result = subprocess.run([sys.executable, "-X", "utf8", "-m", "src.cli.runtime_clock_observations",
        "--output", str(original)], cwd=ROOT, capture_output=True, timeout=30)

    assert result.returncode == 1, (result.stdout, result.stderr)
    assert b"error_type=FileExistsError" in result.stderr
    assert b"private original evidence" not in result.stderr + result.stdout
    assert preserved.read_text(encoding="utf-8") == "private original evidence"
    assert not (original.with_suffix(".summary.json") if existing == "raw" else original).exists()


def test_cli_service_failure_keeps_raw_samples_and_renders_only_error_type(tmp_path, monkeypatch, capsys):
    from contextlib import nullcontext
    from types import SimpleNamespace
    from redis import Redis
    from src.cli.runtime_clock_observations import main
    from src.core import config
    from src.infrastructure import postgres_runtime

    original = originals()[0]
    class Client:
        calls = 0
        closed = False
        def time(self):
            self.calls += 1
            if self.calls > 1:
                raise RuntimeError("private service body and credentials")
            return original["redis_time"]
        def close(self):
            self.closed = True

    class Cursor:
        def execute(self, statement):
            assert statement in {"SET TRANSACTION READ ONLY", "SELECT clock_timestamp() AS observed_at"}
        def fetchone(self):
            return {"observed_at": datetime.fromisoformat(original["postgres_time"])}

    client = Client()
    monkeypatch.setattr(Redis, "from_url", lambda *a, **kw: client)
    monkeypatch.setattr(config, "get_settings", lambda: SimpleNamespace(
        database=SimpleNamespace(redis_url="private connection settings")))
    monkeypatch.setattr(postgres_runtime, "postgres_connect", lambda settings: nullcontext(
        SimpleNamespace(cursor=lambda: nullcontext(Cursor()))))
    output = tmp_path / "partial.jsonl"
    monkeypatch.setattr(sys, "argv", ["clock-observations", "--output", str(output),
        "--duration-seconds", "1", "--interval-seconds", ".001"])

    with pytest.raises(SystemExit) as error:
        main()

    assert error.value.code == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == "runtime_clock_observations_failed error_type=RuntimeError\n"
    assert client.closed and not output.with_suffix(".summary.json").exists()
    sample, = [json.loads(line) for line in output.read_text().splitlines()]
    assert sample["redis_time"] == original["redis_time"]


def test_cli_help_describes_an_explicit_read_only_observation():
    result = subprocess.run([sys.executable, "-X", "utf8", "-m", "src.cli.runtime_clock_observations",
        "--help"], cwd=ROOT, capture_output=True, timeout=30)

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert b"--output" in result.stdout and b"--duration-seconds" in result.stdout
    assert b"read-only" in result.stdout
