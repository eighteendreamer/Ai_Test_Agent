"""Private acceptance evidence preserves the original Docker command outcome."""
import hashlib
import json
import subprocess

import pytest


@pytest.mark.parametrize("outcome", ["success", "failure", "timeout"])
def test_inventory_observer_preserves_outcome_and_redacts_evidence(tmp_path, monkeypatch, outcome):
    from tests.docker_inventory_observation import observe_inventory

    args = ["docker", "ps", "-a", "--no-trunc", "--format", "{{json .}}"]
    private = "fixture-private-credential"
    stdout = 'container Command contains ' + private
    stderr = "daemon connection failed " + private + " password=another-fixture-value"
    result = subprocess.CompletedProcess(args, 0 if outcome == "success" else 1, stdout, stderr)
    failure = subprocess.TimeoutExpired(args, 30, output=stdout.encode(), stderr=stderr.encode())
    calls = []

    def run(command, **kwargs):
        calls.append((command, kwargs))
        if outcome == "timeout":
            raise failure
        return result

    monkeypatch.setattr(subprocess, "run", run)
    path = tmp_path / "inventory.jsonl"
    with observe_inventory(path, known_sensitive_values=[private]):
        if outcome == "timeout":
            with pytest.raises(subprocess.TimeoutExpired) as caught:
                subprocess.run(args, capture_output=True, timeout=30)
            assert caught.value is failure
        else:
            assert subprocess.run(args, capture_output=True, timeout=30) is result
    assert subprocess.run is run
    assert calls == [(args, {"capture_output": True, "timeout": 30})]
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["operation"] == "ps" and row["timeout_seconds"] == 30
    assert row["exit_code"] == (None if outcome == "timeout" else result.returncode)
    assert row["timed_out"] == (outcome == "timeout")
    assert row["stdout_sha256"] == hashlib.sha256(stdout.encode()).hexdigest()
    assert row["stdout_bytes"] == len(stdout.encode())
    assert row["stderr"] == "daemon connection failed [REDACTED] password=[REDACTED]"
    assert private not in path.read_text(encoding="utf-8")
    assert "another-fixture-value" not in path.read_text(encoding="utf-8")
    assert "container Command" not in path.read_text(encoding="utf-8")


def test_inventory_observer_does_not_capture_other_commands(tmp_path, monkeypatch):
    from tests.docker_inventory_observation import observe_inventory

    result = subprocess.CompletedProcess([], 1, "private", "private")
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: result)
    path = tmp_path / "inventory.jsonl"
    with observe_inventory(path):
        assert subprocess.run(["docker", "inspect", "private-target"]) is result
        assert subprocess.run(["other-tool", "ps"]) is result
    assert not path.exists()


def test_observed_launcher_runs_original_cli_with_original_arguments(tmp_path, monkeypatch):
    from pydantic import SecretStr
    from src.core.config import Settings
    from tests import docker_inventory_observation as observer

    settings = Settings()
    settings.api_auth_token = SecretStr("fixture-api-private")
    settings.database.postgres_password = "fixture-pg-private"
    path = tmp_path / "inventory.jsonl"
    arguments = ["--worker-id", "owned-cleanup", "--once"]
    monkeypatch.setattr(observer.sys, "argv", ["observer", str(path), *arguments])
    monkeypatch.setattr("src.core.config.get_settings", lambda: settings)
    result = subprocess.CompletedProcess([], 1, "private container command",
        "fixture-api-private fixture-pg-private daemon failed")
    monkeypatch.setattr(subprocess, "run", lambda *_args, **_kwargs: result)
    calls = []

    def run_module(name, *, run_name):
        calls.append((name, run_name, observer.sys.argv.copy()))
        assert subprocess.run(["docker.exe", "ps"], timeout=30) is result

    monkeypatch.setattr(observer.runpy, "run_module", run_module)
    observer.main()
    assert calls == [("src.cli.run_resource_cleanup_worker", "__main__",
        ["src.cli.run_resource_cleanup_worker", *arguments])]
    row = json.loads(path.read_text(encoding="utf-8"))
    assert row["stderr"] == "[REDACTED] [REDACTED] daemon failed"
