"""Verify the report contract against actual pytest sessions, not app bugs."""

from __future__ import annotations

import hashlib
import json
import os
import runpy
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


def test_memory_retrieval_requires_separate_provider_authorization(monkeypatch):
    # Reproduce the 402 run's collection conditions without executing any test body.
    path = PROJECT_ROOT / "tests/test_live_memory_vector_retrieval.py"
    def skipped():
        case = runpy.run_path(str(path))["test_live_authoritative_retrieval_and_redis_outage"]
        return any(mark.name == "skipif" and mark.args[0] for mark in case.pytestmark)

    monkeypatch.setenv("RUN_LIVE_POSTGRES_TESTS", "1")
    monkeypatch.setenv("RUN_LIVE_REDIS_TESTS", "1")
    monkeypatch.setenv("RUN_LIVE_REDIS_VECTOR_TESTS", "1")
    flag = "RUN_LIVE_MEMORY_EMBEDDING_PROVIDER"
    monkeypatch.delenv(flag, raising=False)
    assert skipped()
    monkeypatch.setenv(flag, "0")
    assert skipped()
    monkeypatch.setenv(flag, "1")
    assert not skipped()
    monkeypatch.setenv("RUN_LIVE_REDIS_VECTOR_TESTS", "0")
    assert skipped()
    monkeypatch.setenv("RUN_LIVE_REDIS_VECTOR_TESTS", "1")
    monkeypatch.setenv("RUN_LIVE_POSTGRES_TESTS", "0")
    assert skipped()


def test_each_profile_enables_exactly_its_declared_live_flags(monkeypatch):
    from scripts.run_test_quality_gate import LIVE_FLAGS, PROFILES, configure_live_environment

    # Exercise profile selection only. Never run the paid profiles here.
    for profile, spec in PROFILES.items():
        inherited = {flag: "1" for flag in LIVE_FLAGS}
        inherited.update(RUN_LIVE_AGENT_CASE_CONTEXT_MODEL="1", QA_RUN_LIVE_RUSTFS_TESTS="1")
        monkeypatch.setattr(os, "environ", inherited)
        recorded = configure_live_environment(profile)
        assert recorded["RUN_LIVE_MEMORY_EMBEDDING_PROVIDER"] == "0"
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


def test_v4_local_gate_is_bound_to_the_reviewed_loopback_cases(monkeypatch):
    from scripts import run_test_quality_gate as gate

    catalogue = json.loads((RUNNER.parent / "framework_mode_acceptance_v4.json").read_bytes())
    profile = gate.PROFILES["v4-local"]
    assert set(profile["targets"]) == {row["target"] for key, row in catalogue.items()
                                      if key != "security_testing"}
    assert len(profile["targets"]) == 7
    assert {k: len(v["local_cases"]) for k, v in catalogue.items()} == {
        "default": 2, "code_review": 2, "api_testing": 7, "ui_automation": 1,
        "performance_testing": 2, "smoke_testing": 1, "compatibility_testing": 8,
        "security_testing": 0,
    }
    monkeypatch.setattr(os, "environ", dict(os.environ))
    monkeypatch.setenv("RUN_CONFIGURED_CODE_REVIEW_QUALITY_TESTS", "1")
    monkeypatch.setenv("RUN_LIVE_MODEL_TOOL_TESTS", "1")
    enabled = gate.configure_live_environment("v4-local")
    assert os.environ["RUN_CONFIGURED_CODE_REVIEW_QUALITY_TESTS"] == "0"
    assert enabled["RUN_LIVE_MODEL_TOOL_TESTS"] == enabled["RUN_LIVE_DOCKER_TESTS"] == "0"
    assert enabled["RUN_LIVE_EXECUTION_CLI_TESTS"] == "1"
    manifest = {row["path"] for row in gate.source_manifest()["files"]}
    assert {"scripts/framework_mode_acceptance_v4.json", "../requirements.lock", "../uv.lock"} <= manifest


def test_current_mode_results_require_exact_parameters_and_unchanged_source():
    from scripts import run_test_quality_gate as gate

    catalogue = json.loads((RUNNER.parent / "framework_mode_acceptance_v4.json").read_bytes())
    cases = [{"nodeid": row["target"] + suffix, "outcome": "passed"}
             for row in catalogue.values() for suffix in row["local_cases"]]
    result = gate.local_mode_evidence(cases, source_unchanged=True)
    assert result["security_testing"]["status"] == "not_run"
    assert all(row["status"] == "passed" for key, row in result.items() if key != "security_testing")
    first, second = cases[:2]
    for altered in (cases[1:], [second, *cases[1:]], [{**first, "nodeid": first["nodeid"] + "-other"}, *cases[1:]],
                    [{**first, "outcome": "skipped"}, *cases[1:]], [first, *cases]):
        result = gate.local_mode_evidence(altered, source_unchanged=True)
        assert result["default"]["status"] == "partial"
        assert result["code_review"]["status"] == "passed"
    failed = gate.local_mode_evidence([{**first, "outcome": "failed"}, *cases[1:]], source_unchanged=True)
    assert failed["default"]["status"] == "failed"
    changed = gate.local_mode_evidence(cases, source_unchanged=False)
    assert {x["status"] for x in changed.values()} == {"partial", "not_run"}
    assert gate.local_mode_evidence([], source_unchanged=True)["default"]["status"] == "not_run"


def test_expected_mode_omission_cannot_pass_a_green_pytest_run():
    from scripts import run_test_quality_gate as gate

    evidence = {"selected": 1, "counts": {"passed": 1, "failed": 0}, "deselected": [],
                "collection_skips": [], "collection_errors": [],
                "local_modes": {"default": {"status": "partial", "required_in_profile": True}}}
    assert gate.classify_run(evidence, 0, diagnostic=False) == ("partial", 2)
    evidence["local_modes"]["default"]["status"] = "passed"
    evidence["local_modes"]["security_testing"] = {"status": "not_run", "required_in_profile": False}
    assert gate.classify_run(evidence, 0, diagnostic=False) == ("passed", 0)


def test_local_profile_requires_explicit_isolation_before_collection(monkeypatch):
    from scripts import run_test_quality_gate as gate
    import pytest

    isolated = dict(DATABASE__POSTGRES_HOST="127.0.0.1", DATABASE__POSTGRES_PORT="55439",
                    DATABASE__POSTGRES_DATABASE="qa_gate", DATABASE__REDIS_URL="redis://localhost/4",
                    QA_ISOLATED_RUNTIME_REDIS_URL="redis://localhost/3",
                    QA_REPLAY_WORKER_SHARED_REDIS_URL="redis://localhost/3",
                    FRAMEWORK_BACKUP_POSTGRES_CONTAINER="local", FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT="55440")
    monkeypatch.setattr(os, "environ", isolated.copy())
    gate.validate_local_environment()
    for key, value in [*((key, "") for key in isolated if key != "FRAMEWORK_BACKUP_POSTGRES_CONTAINER"),
                       ("DATABASE__POSTGRES_PORT", "05432"), ("FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT", "5432"),
                       ("DATABASE__POSTGRES_HOST", "remote.invalid"), ("QA_ISOLATED_RUNTIME_REDIS_URL", "redis://remote.invalid/3")]:
        monkeypatch.setattr(os, "environ", {**isolated, key: value})
        with pytest.raises(ValueError, match=key):
            gate.validate_local_environment()


def test_repeated_node_cannot_collapse_to_one_passing_case(tmp_path):
    from scripts import run_test_quality_gate as gate
    from types import SimpleNamespace

    observer = gate.ExecutionEvidence()
    case = SimpleNamespace(nodeid="example", path=RUNNER)
    observer.pytest_collection_finish(SimpleNamespace(items=[case, case]))
    for phase in ("setup", "call", "teardown") * 2:
        observer.pytest_runtest_logreport(SimpleNamespace(nodeid=case.nodeid, when=phase,
            outcome="passed", duration=0, skipped=False))
    result = observer.summary()
    assert gate.classify_run(result, 0, diagnostic=False) == ("partial", 2)
    assert result["duplicate_nodeids"] == ["example"]


def test_system_summary_preserves_current_mode_scope(monkeypatch):
    monkeypatch.syspath_prepend(str(RUNNER.parent))
    import run_system_acceptance as system

    extra = dict(product_sha256="a" * 64, source_sha256="b" * 64, junit_sha256="c" * 64,
                 source_unchanged=False, local_modes={"security_testing": {"status": "not_run"}})
    report = dict(profile="v4-local", status="partial", **extra)
    summary = system.profile_summary(report, "report.json")
    assert {key: summary[key] for key in extra} == extra
    assert "local_modes" not in system.profile_summary(dict(profile="targeted", status="passed"), "old")
