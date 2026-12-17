"""Verify the report contract against actual pytest sessions, not app bugs."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUNNER = PROJECT_ROOT / "scripts" / "run_test_quality_gate.py"


def run_gate(output: Path, target: str):
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTEST_ADDOPTS="--deselect=unused")
    process = subprocess.run(
        [sys.executable, str(RUNNER), "--profile", "targeted", "--target", target,
         "--output-root", str(output)],
        cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )
    reports = sorted(output.glob("*/report.json"))
    assert reports, process.stdout + process.stderr
    return process, reports[-1], json.loads(reports[-1].read_text(encoding="utf-8"))


def test_real_route_regression_report_preserves_versions_and_results(tmp_path):
    process, path, report = run_gate(tmp_path, "tests/test_integration_route_status.py")
    assert process.returncode == 0, process.stdout + process.stderr
    assert report["status"] == "passed"
    assert report["counts"]["passed"] == report["selected"] == 11
    assert report["release_ready"] is False
    assert report["environment_flags"]["RUN_LIVE_POSTGRES_TESTS"] == "0"
    assert len(report["commit"]) == 40
    manifest = json.loads((path.parent / "sources.json").read_text(encoding="utf-8"))
    assert manifest["sha256"] == report["source_sha256"]
    expected = hashlib.sha256((PROJECT_ROOT / "tests/test_integration_route_status.py").read_bytes()).hexdigest()
    assert report["test_files"][str(PROJECT_ROOT / "tests/test_integration_route_status.py")] == expected
    assert (path.parent / "junit.xml").is_file()
    saved = path.read_bytes()
    again, _, _ = run_gate(tmp_path, "tests/test_integration_route_status.py")
    assert again.returncode == 0, again.stdout + again.stderr
    assert len(list(tmp_path.glob("*/report.json"))) == 2
    assert path.read_bytes() == saved


def test_existing_opt_in_browser_tests_are_not_reported_as_passed(tmp_path):
    process, _, report = run_gate(tmp_path, "tests/test_live_browser_lifecycle.py")
    assert process.returncode == 2, process.stdout + process.stderr
    assert report["pytest_exit_code"] == 0
    assert report["status"] == "partial"
    assert report["counts"]["skipped"] == report["selected"] > 0
    assert report["counts"]["passed"] == 0
    assert all(case["phases"][0]["reason"] for case in report["cases"])


def test_targeted_profile_does_not_inherit_unlisted_live_opt_ins(tmp_path, monkeypatch):
    # Observe collection-time flags without importing a provider or opening a connection.
    flags = ("RUN_LIVE_AGENT_CASE_CONTEXT_MODEL", "RUN_LIVE_PLAN_RUN_CREATION",
             "QA_RUN_LIVE_RUSTFS_TESTS", "QA_RUN_LIVE_FUTURE_FIXTURE")
    for flag in flags:
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("QA_GATE_UNRELATED", "preserved")
    sample = tmp_path / "test_live_environment.py"
    sample.write_text(
        "import os\n"
        f"enabled = [key for key in {flags!r} if os.getenv(key) == '1']\n"
        "def test_profile():\n"
        "    assert enabled == []\n"
        "    assert os.environ['QA_GATE_UNRELATED'] == 'preserved'\n",
        encoding="utf-8",
    )
    process, _, report = run_gate(tmp_path / "reports", str(sample))
    assert process.returncode == 0, process.stdout + process.stderr
    assert report["counts"]["passed"] == report["selected"] == 1
    assert set(report["environment_flags"].values()) == {"0"}
    assert "QA_RUN_LIVE_FUTURE_FIXTURE" not in report["environment_flags"]
    assert all(os.environ[flag] == "1" for flag in flags)


def test_each_profile_enables_exactly_its_declared_live_flags(monkeypatch):
    from scripts.run_test_quality_gate import LIVE_FLAGS, PROFILES, configure_live_environment

    # Exercise profile selection only. Never run the paid profiles here.
    for profile, spec in PROFILES.items():
        inherited = {flag: "1" for flag in LIVE_FLAGS}
        inherited.update(RUN_LIVE_AGENT_CASE_CONTEXT_MODEL="1", QA_RUN_LIVE_RUSTFS_TESTS="1")
        monkeypatch.setattr(os, "environ", inherited)
        recorded = configure_live_environment(profile)
        assert inherited == recorded
        assert {key for key, value in recorded.items() if value == "1"} == set(spec["flags"])


def test_reporter_does_not_count_successful_call_with_failed_teardown(tmp_path):
    # A reporter protocol fixture; this is not evidence of an application defect.
    sample = tmp_path / "test_teardown_contract.py"
    sample.write_text(
        "import pytest\n"
        "@pytest.fixture\n"
        "def cleanup():\n"
        "    yield\n"
        "    raise RuntimeError('reporter fixture cleanup failure')\n"
        "def test_call(cleanup):\n"
        "    assert True\n", encoding="utf-8",
    )
    process, _, report = run_gate(tmp_path / "reports", str(sample))
    assert process.returncode == 1, process.stdout + process.stderr
    assert report["status"] == "failed"
    assert report["counts"]["failed"] == 1
    assert report["counts"]["passed"] == 0
    assert report["cases"][0]["phases"][-1]["phase"] == "teardown"


def test_collection_skip_cannot_disappear_behind_a_passing_module(tmp_path, monkeypatch):
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_ok.py").write_text("def test_ok(): pass\n", encoding="utf-8")
    (suite / "test_absent.py").write_text(
        "import pytest\npytest.skip('missing fixture', allow_module_level=True)\n", encoding="utf-8")
    process, _, report = run_gate(tmp_path / "reports", str(suite))
    assert process.returncode == 2, process.stdout + process.stderr
    assert report["pytest_exit_code"] == 0 and report["status"] == "partial"
    assert report["selected"] == report["counts"]["passed"] == 1
    assert report["counts"]["skipped"] == 0 and not report["collection_errors"]
    skipped, = report["collection_skips"]
    assert skipped.endswith("test_absent.py") and report["release_ready"] is False
    assert json.loads(process.stdout.splitlines()[-1])["collection_skips"] == 1
    monkeypatch.syspath_prepend(str(RUNNER.parent))
    import run_system_acceptance as system

    summary = system.profile_summary(report, "gates/targeted/report.json")
    assert summary["collection_skips"] == [skipped] and summary["status"] == "partial"
    del report["collection_skips"]
    assert system.profile_summary(report, "old/report.json")["collection_skips"] is None


def test_reporter_records_collection_failure_without_passing_empty_suite(tmp_path):
    sample = tmp_path / "test_collection_contract.py"
    sample.write_text("raise RuntimeError('reporter fixture collection failure')\n", encoding="utf-8")
    process, _, report = run_gate(tmp_path / "reports", str(sample))
    assert process.returncode != 0, process.stdout + process.stderr
    assert report["status"] == "failed"
    assert report["collection_errors"]
    assert report["counts"]["passed"] == 0
