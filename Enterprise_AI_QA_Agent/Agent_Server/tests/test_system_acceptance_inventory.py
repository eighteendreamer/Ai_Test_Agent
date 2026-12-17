"""The v4 inventory links evidence without launching any mode or reading settings."""
import hashlib
import json
import subprocess
import sys

from scripts import system_acceptance_inventory as source


def test_inventory_distinguishes_required_modes_from_skill_placeholders():
    report = source.inventory()
    modes = {item["key"]: item for item in report["mode_manifests"]}
    active = {key for key, item in modes.items() if not item["placeholder"]}
    assert active == {"default", "code_review", "api_testing", "ui_automation",
                      "security_testing", "performance_testing", "smoke_testing", "compatibility_testing"}
    assert len(modes) == len(report["mode_manifests"]) == 14
    assert report["release_ready"] is False
    catalogue = (source.SERVER / "scripts/framework_mode_acceptance_v4.json").read_bytes()
    assert active == set(json.loads(catalogue))
    assert report["framework_catalogue_sha256"] == hashlib.sha256(catalogue).hexdigest()
    for key, item in modes.items():
        assert item["harness_key"] and item["module"] == key + "_mode"
        if key not in active:
            assert item["acceptance"] == {"status": "placeholder", "required": False}
            continue
        check = item["acceptance"]
        assert check["status"] == "not_run" and check["required"] is True
        assert all(check[field] for field in ("runtime", "entry", "resources", "frozen_input", "trace",
                                              "oracle", "fault", "cleanup", "remaining"))
        target = check["target"].split("::")
        path = source.SERVER / target[0]
        assert path.is_file() and "def " + target[1] + "(" in path.read_text(encoding="utf-8")
        historical = check["history"]
        assert historical["level"] in {"E2", "E3"} and historical["section"] > 0
        assert historical["verification"] == "not_checked" and historical["passed"] > 0
        assert len(bytes.fromhex(historical["sha256"])) == 32


def test_cli_keeps_missing_and_changed_history_out_of_current_results(tmp_path):
    output = tmp_path / "inventory.json"
    changed = tmp_path / "f1272-formal-api.xml"
    changed.write_text("untrusted content", encoding="utf-8")
    process = subprocess.run([sys.executable, "-X", "utf8", "-m", "scripts.system_acceptance_inventory",
        "--output", str(output), "--evidence-root", str(tmp_path)], cwd=source.SERVER,
        capture_output=True, text=True, encoding="utf-8")
    assert process.returncode == 0, process.stdout + process.stderr
    assert json.loads(process.stdout.splitlines()[0])["modes"] == 14 and not process.stderr
    report = json.loads(output.read_bytes())
    checks = {item["key"]: item["acceptance"] for item in report["mode_manifests"] if not item["placeholder"]}
    assert checks["api_testing"]["history"]["verification"] == "digest_mismatch"
    assert checks["default"]["history"]["verification"] == "missing"
    assert all(check["status"] == "not_run" for check in checks.values())
    assert report["release_ready"] is False and "untrusted content" not in output.read_text(encoding="utf-8")


def test_archive_verification_is_scoped_to_the_named_module_and_target(tmp_path):
    path = tmp_path / "sample.xml"
    path.write_bytes(b'<testsuites><testsuite><testcase classname="tests.test_sample" name="test_run[a]"/>'
                     b'<testcase classname="tests.test_other" name="test_run[b]"/></testsuite></testsuites>')
    history = {"file": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "passed": 1}
    target = "tests/test_sample.py::test_run"
    assert source.verify_history(history, target, [tmp_path]) == "matched"
    assert source.verify_history(history, target, [tmp_path, tmp_path]) == "ambiguous"
    assert source.verify_history(history, target + "_other", [tmp_path]) == "scope_mismatch"
    assert source.verify_history({**history, "passed": 2}, target, [tmp_path]) == "scope_mismatch"
    path.write_bytes(path.read_bytes().replace(b'name="test_run[a]"/>', b'name="test_run[a]"><skipped/></testcase>'))
    history["sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
    assert source.verify_history(history, target, [tmp_path]) == "scope_mismatch"
