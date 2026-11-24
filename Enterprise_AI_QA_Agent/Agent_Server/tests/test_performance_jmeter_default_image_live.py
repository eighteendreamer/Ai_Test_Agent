"""Actual default JMeter 5.6.3 closed-ramp and fixed-smoke acceptance."""
import asyncio
import csv
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
from types import SimpleNamespace

import pytest

from src.application.performance.engine_adapter import RunOptions
from src.application.performance.jmeter_engine_adapter import JMeterEngineAdapter
from src.application.performance.perf_runner_service import ExecutionResult, PerfRunnerService
from src.core.config import get_settings
from src.core.request_context import bind_request_context
from src.modes.performance_testing_mode.plan_state import (
    PerfPlan,
    PerfRun,
    PerfTarget,
    PerfWorkloadConfig,
    RampStage,
    SmokeConfig,
)
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser
from src.runtime.docker_resource_manager import DockerResourceManager
from src.runtime.postgres_resource_allocation_store import PostgresResourceAllocationStore
from tests.test_live_resource_leases import _complete_real_cleanup, manager as live_resource_manager


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_LIVE_JMETER_563") != "1",
    reason="requires the explicitly enabled default JMeter 5.6.3 Docker image",
)


def _write_text(path: Path, value: str) -> None:
    with path.open("w", encoding="utf-8", newline="\n") as stream:
        stream.write(value)


def _run_command(command, directory: str) -> list[str]:
    return [part.replace("/work/", f"/work/{directory}/") for part in command.command]


def _read_run(work: Path, name: str, adapter: JMeterEngineAdapter, plan: PerfPlan | None):
    stats_path = work / name / "report" / "statistics.json"
    jtl_path = work / name / "result.jtl"
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    jtl = jtl_path.read_text(encoding="utf-8")
    if plan is not None:
        stats["__jtl"] = jtl
    metrics = adapter.parse_results(json.dumps(stats, ensure_ascii=False), plan=plan) if plan is not None else None
    return stats, jtl, metrics


def _copy_evidence(source: Path, destination: str | None) -> None:
    if not destination:
        return
    target = Path(destination)
    target.mkdir(parents=True, exist_ok=True)
    for path in source.iterdir():
        copied = target / path.name
        if path.is_dir():
            shutil.copytree(path, copied, dirs_exist_ok=True)
        else:
            shutil.copy2(path, copied)


def test_default_jmeter_image_runs_ramp_and_smoke_without_external_services(tmp_path):
    adapter = JMeterEngineAdapter(rewrite_localhost=False)
    plan = PerfPlan(
        engine="jmeter",
        run_intent="regression",
        targets=[PerfTarget(name="loopback", url="http://127.0.0.1:18080/health")],
        workload=PerfWorkloadConfig(
            model="closed",
            mode="ramping_vus",
            virtual_users=3,
            hold_seconds=6,
            ramp_stages=[
                RampStage(target=1, duration="1s"),
                RampStage(target=2, duration="1s"),
                RampStage(target=3, duration="4s"),
            ],
        ),
        smoke=SmokeConfig(vus=1, iterations=3, expect_status=[200]),
    )

    work = tmp_path / "work"
    ramp_dir, smoke_dir = work / "ramp", work / "smoke"
    ramp_dir.mkdir(parents=True)
    smoke_dir.mkdir(parents=True)
    ramp_script = adapter.build_script(plan)
    smoke_script = adapter.build_smoke_script(plan)
    _write_text(ramp_dir / ramp_script.filename, ramp_script.script_content)
    _write_text(smoke_dir / smoke_script.filename, smoke_script.script_content)

    ramp_command = adapter.run_command(ramp_script, RunOptions(timeout_seconds=120))
    smoke_command = adapter.run_command(smoke_script, adapter.build_smoke_options(plan))
    ramp_command_parts = _run_command(ramp_command, "ramp")
    smoke_command_parts = _run_command(smoke_command, "smoke")
    server_script = """#!/bin/sh
IFS= read -r request
printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok'
"""
    _write_text(work / "respond.sh", server_script)
    _write_text(
        work / "run.sh",
        "\n".join(
            [
                "#!/bin/sh",
                "set -eu",
                "chmod +x /work/respond.sh",
                "busybox nc -lk -s 127.0.0.1 -p 18080 -e /work/respond.sh >/work/responder.log 2>&1 &",
                "responder_pid=$!",
                "cleanup() { kill \"$responder_pid\" 2>/dev/null || true; }",
                "trap cleanup EXIT",
                "sleep 0.2",
                "jmeter --version > /work/version.txt 2>&1",
                shlex.join(ramp_command_parts),
                shlex.join(smoke_command_parts),
                "",
            ]
        ),
    )

    mount = f"type=bind,source={work.resolve()},target=/work"
    docker_argv = [
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network",
        "none",
        "--hostname",
        "localhost",
        "--mount",
        mount,
        "--entrypoint",
        "sh",
        adapter.default_image,
        "/work/run.sh",
    ]
    try:
        result = subprocess.run(
            docker_argv,
            check=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=150,
        )
    except subprocess.TimeoutExpired as exc:
        _write_text(work / "docker.stdout", str(exc.stdout or ""))
        _write_text(work / "docker.stderr", str(exc.stderr or ""))
        _copy_evidence(work, os.getenv("QA_JMETER_563_EVIDENCE_DIR"))
        raise
    _write_text(work / "docker.stdout", result.stdout)
    _write_text(work / "docker.stderr", result.stderr)
    evidence = os.getenv("QA_JMETER_563_EVIDENCE_DIR")
    _copy_evidence(work, evidence)
    assert result.returncode == 0, (
        f"default JMeter container failed (exit {result.returncode})\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )

    version = (work / "version.txt").read_text(encoding="utf-8")
    assert "5.6.3" in version
    ramp_stats, ramp_jtl, ramp_metrics = _read_run(work, "ramp", adapter, plan)
    smoke_stats, smoke_jtl, _ = _read_run(work, "smoke", adapter, None)
    total_samples = int(ramp_stats["Total"]["sampleCount"])
    ramp_rows = list(csv.DictReader(ramp_jtl.splitlines()))
    smoke_rows = list(csv.DictReader(smoke_jtl.splitlines()))
    stages = ramp_metrics.raw_data["stages"]
    assert total_samples == len(ramp_rows) == sum(stage["samples"] for stage in stages)
    assert [stage["stage_index"] for stage in stages] == [0, 1, 2]
    assert all(stage["samples"] > 0 for stage in stages)
    assert all(stage["error_count"] == 0 and stage["status_codes"] == {"200": stage["samples"]}
        for stage in stages)
    assert all(row["qa_stage_index"] in {"0", "1", "2"} for row in ramp_rows)
    assert [row["responseCode"] for row in smoke_rows] == ["200", "200", "200"]
    assert len(smoke_rows) == int(smoke_stats["Total"]["sampleCount"]) == 3

    report = PerfReportBuilder().build(
        PerfResultParser().parse(ramp_metrics), plan,
        PerfRun(status="completed", exit_code=0),
    )
    assert len(report.metrics.stages) == 3
    assert all(stage.samples > 0 for stage in report.metrics.stages)
    _write_text(
        work / "facts.json",
        json.dumps(
            {
                "scope": "default JMeter image, generated JMX, loopback only, no application or database",
                "image": adapter.default_image,
                "version": version.strip(),
                "ramp_total_samples": total_samples,
                "ramp_stage_samples": [stage["samples"] for stage in stages],
                "smoke_samples": len(smoke_rows),
                "stage_metrics": stages,
            },
            ensure_ascii=False,
            indent=2,
        ),
    )
    _copy_evidence(work, evidence)


class _NetworkNoneRunner(PerfRunnerService):
    """Keep production Runner methods while isolating only Docker allocation."""

    def __init__(self, root: Path):
        settings = SimpleNamespace(orchestration=SimpleNamespace(
            performance_max_concurrent_runs=1,
            performance_runner_docker_container_prefix="qa-jmeter-live",
            performance_runner_docker_workdir="/work",
            performance_runner_backend="docker",
        ))
        super().__init__(settings, docker_resources=object())
        self._root = root

    async def _run_in_docker(self, cmd, script, name, timeout_seconds):
        work = self._root / name
        work.mkdir(parents=True, exist_ok=True)
        _write_text(work / script.filename, script.script_content)
        _write_text(work / "respond.sh", """#!/bin/sh
IFS= read -r request
printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok'
""")
        command = list(cmd.command)
        _write_text(work / "run.sh", "\n".join([
            "#!/bin/sh", "set -eu", "chmod +x /work/respond.sh",
            "busybox nc -lk -s 127.0.0.1 -p 18080 -e /work/respond.sh >/work/responder.log 2>&1 &",
            "responder_pid=$!", "cleanup() { kill \"$responder_pid\" 2>/dev/null || true; }",
            "trap cleanup EXIT", "sleep 0.2", shlex.join(command), "",
        ]))
        mount = f"type=bind,source={work.resolve()},target=/work"
        argv = ["docker", "run", "--rm", "--pull=never", "--network", "none",
            "--hostname", "localhost", "--mount", mount, "--entrypoint", "sh", cmd.image, "/work/run.sh"]
        try:
            result = await asyncio.to_thread(subprocess.run, argv, check=False, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=timeout_seconds)
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout.decode("utf-8", errors="replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", errors="replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            return ExecutionResult(-1, stdout, stderr or "timeout", timed_out=True)
        _write_text(work / "docker.stdout", result.stdout)
        _write_text(work / "docker.stderr", result.stderr)
        stats_path = work / "report" / "statistics.json"
        jtl_path = work / "result.jtl"
        summary = ""
        if stats_path.is_file():
            stats = json.loads(stats_path.read_text(encoding="utf-8"))
            if jtl_path.is_file():
                stats["__jtl"] = jtl_path.read_text(encoding="utf-8")
            summary = json.dumps(stats, ensure_ascii=False)
        return ExecutionResult(result.returncode, result.stdout, result.stderr, summary_json=summary)


@pytest.mark.asyncio
async def test_default_jmeter_image_flows_through_performance_runner_methods(tmp_path):
    adapter = JMeterEngineAdapter(rewrite_localhost=False)
    plan = PerfPlan(
        engine="jmeter",
        run_intent="regression",
        targets=[PerfTarget(name="loopback", url="http://127.0.0.1:18080/health")],
        workload=PerfWorkloadConfig(
            model="closed",
            mode="ramping_vus",
            virtual_users=3,
            hold_seconds=6,
            ramp_stages=[
                RampStage(target=1, duration="1s"),
                RampStage(target=2, duration="1s"),
                RampStage(target=3, duration="4s"),
            ],
        ),
        smoke=SmokeConfig(vus=1, iterations=3, expect_status=[200]),
    )
    root = tmp_path / "runner"
    root.mkdir()
    runner = _NetworkNoneRunner(root)
    script = adapter.build_script(plan)

    run = await runner.execute(plan, script, RunOptions(timeout_seconds=120), adapter)
    smoke = await runner.run_smoke(plan, script, adapter)

    stages = run.raw_metrics["raw_data"]["stages"]
    assert run.backend == "docker" and run.status == "completed" and run.exit_code == 0
    assert run.raw_metrics["samples"] == sum(stage["samples"] for stage in stages)
    assert len(stages) == 3 and all(stage["samples"] > 0 for stage in stages)
    assert all(stage["error_count"] == 0 and stage["status_codes"] == {"200": stage["samples"]}
        for stage in stages)
    assert smoke.passed and smoke.checked_status == [200]
    assert smoke.request_validation["status"] == "passed"
    _write_text(root / "facts.json", json.dumps({
        "scope": "PerfRunnerService execute/run_smoke with isolated network-none Docker boundary",
        "image": adapter.default_image,
        "run_status": run.status,
        "run_samples": run.raw_metrics["samples"],
        "stage_samples": [stage["samples"] for stage in stages],
        "smoke_passed": smoke.passed,
        "smoke_checked_status": smoke.checked_status,
        "smoke_request_validation": smoke.request_validation,
        "resource_lease_and_artifact_persistence": "not exercised",
    }, ensure_ascii=False, indent=2))
    _copy_evidence(root, os.getenv("QA_JMETER_563_RUNNER_EVIDENCE_DIR"))


class _LoopbackJMeterAdapter(JMeterEngineAdapter):
    """Start the responder inside the same network-none container as JMeter."""

    def run_command(self, script, run_opts):
        command = super().run_command(script, run_opts)
        responder = """#!/bin/sh
IFS= read -r request
printf 'HTTP/1.1 200 OK\\r\\nContent-Type: text/plain\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\nok'
"""
        command.command = ["sh", "-c", "\n".join([
            "set -eu",
            "cat > /work/respond.sh <<'QA_RESPONDER'",
            responder.rstrip("\n"),
            "QA_RESPONDER",
            "chmod +x /work/respond.sh",
            "busybox nc -lk -s 127.0.0.1 -p 18080 -e /work/respond.sh >/work/responder.log 2>&1 &",
            "responder_pid=$!",
            'cleanup() { kill "$responder_pid" 2>/dev/null || true; }',
            "trap cleanup EXIT",
            "sleep 0.2",
            shlex.join(command.command),
            "",
        ])]
        return command


class _NetworkNoneDockerResources(DockerResourceManager):
    """Exercise production allocation while keeping the test container isolated."""

    def __init__(self, settings, *, lease_manager, allocation_store):
        super().__init__(settings, lease_manager=lease_manager, allocation_store=allocation_store)
        self.created = []
        self.network_modes = []

    async def execute(self, create_args, *, name_prefix, timeout_seconds):
        return await super().execute(["--network", "none", "--hostname", "localhost", *create_args], name_prefix=name_prefix,
            timeout_seconds=timeout_seconds)

    async def _command(self, arguments, *, timeout):
        result = await super()._command(arguments, timeout=timeout)
        if arguments and arguments[0] == "create" and result[0] == 0:
            labels = [arguments[index + 1] for index, value in enumerate(arguments[:-1]) if value == "--label"]
            allocation_id = next(label.split("=", 1)[1] for label in labels
                if label.startswith("qa.allocation_id="))
            container_id = result[1].strip()
            self.created.append({"allocation_id": allocation_id, "container_id": container_id})
            inspected = await super()._command(
                ["inspect", "--format", "{{.HostConfig.NetworkMode}}", container_id], timeout=timeout)
            if inspected[0] != 0:
                raise RuntimeError(f"Cannot inspect isolated JMeter container network mode: {inspected[2]}")
            self.network_modes.append(inspected[1].strip())
        return result


class _ObservedRunner(PerfRunnerService):
    """Retain command streams from the unmodified domain Runner path."""

    def __init__(self, settings, *, docker_resources):
        super().__init__(settings, docker_resources=docker_resources)
        self.last_execution = None

    async def _run_in_docker(self, cmd, script, name, timeout_seconds):
        self.last_execution = await super()._run_in_docker(cmd, script, name, timeout_seconds)
        return self.last_execution


@pytest.mark.skipif(os.getenv("RUN_LIVE_DOCKER_TESTS") != "1",
    reason="requires isolated PostgreSQL/Redis and live Docker allocation")
@pytest.mark.asyncio
async def test_default_jmeter_runner_uses_real_docker_lease_and_postgres_allocation(tmp_path,
        live_resource_manager):
    lease_manager, _ = live_resource_manager
    settings = get_settings().model_copy(deep=True)
    settings.orchestration.performance_runner_backend = "docker"
    settings.orchestration.resource_default_lease_seconds = 30
    allocations = PostgresResourceAllocationStore(settings)
    await allocations.initialize()
    docker = _NetworkNoneDockerResources(settings, lease_manager=lease_manager, allocation_store=allocations)
    runner = _ObservedRunner(settings, docker_resources=docker)
    adapter = _LoopbackJMeterAdapter(rewrite_localhost=False)
    plan = PerfPlan(
        engine="jmeter",
        run_intent="regression",
        targets=[PerfTarget(name="loopback", url="http://127.0.0.1:18080/health")],
        workload=PerfWorkloadConfig(
            model="closed",
            mode="ramping_vus",
            virtual_users=3,
            hold_seconds=6,
            ramp_stages=[
                RampStage(target=1, duration="1s"),
                RampStage(target=2, duration="1s"),
                RampStage(target=3, duration="4s"),
            ],
        ),
        smoke=SmokeConfig(vus=1, iterations=3, expect_status=[200]),
    )
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    run = None
    try:
        with bind_request_context(project_id="p-live-perf", session_id="s-live-perf", run_id="r-live-perf",
                run_item_id="i-live-perf", attempt_id="a-live-perf", worker_id="perf-live"):
            run = await runner.execute(plan, adapter.build_script(plan), RunOptions(timeout_seconds=120), adapter)

        created = docker.created
        metrics = run.raw_metrics or {}
        raw_data = dict(metrics.get("raw_data") or {})
        jtl = raw_data.pop("__jtl", "")
        facts = {
            "scope": ("PerfRunnerService.execute with production DockerResourceManager, isolated Redis lease and PG "
                "allocation; network-none loopback only"),
            "run_status": run.status,
            "backend": run.backend,
            "exit_code": run.exit_code,
            "container_id": created[0]["container_id"] if created else "",
            "allocation_id": created[0]["allocation_id"] if created else "",
            "network_modes": docker.network_modes,
            "metrics": {**metrics, "raw_data": raw_data},
        }
        _write_text(evidence / "facts.json", json.dumps(facts, ensure_ascii=False, indent=2))
        if runner.last_execution is not None:
            _write_text(evidence / "docker.stdout", runner.last_execution.stdout)
            _write_text(evidence / "docker.stderr", runner.last_execution.stderr)
            _write_text(evidence / "summary.json", runner.last_execution.summary_json)
        if jtl:
            _write_text(evidence / "result.jtl", jtl)
        _copy_evidence(evidence, os.getenv("QA_JMETER_563_RESOURCE_EVIDENCE_DIR"))

        assert run.backend == "docker" and run.status == "completed" and run.exit_code == 0, run
        stages = run.raw_metrics["raw_data"]["stages"]
        assert run.raw_metrics["samples"] == sum(stage["samples"] for stage in stages)
        assert len(stages) == 3 and all(stage["samples"] > 0 for stage in stages)
        assert all(stage["error_count"] == 0 and stage["status_codes"] == {"200": stage["samples"]}
            for stage in stages)
        assert len(created) == 1 and docker.network_modes == ["none"]
        assert run.container_or_cluster == created[0]["container_id"]
        record = (await allocations.get_many([created[0]["allocation_id"]], namespace=lease_manager.namespace))[
            created[0]["allocation_id"]]
        assert record["container_id"] == created[0]["container_id"]
        assert record["lease_record"]["run_id"] == "r-live-perf"
        assert record["lease_record"]["run_item_id"] == "i-live-perf"
        assert record["lease_record"]["attempt_id"] == "a-live-perf"
        inspected = await asyncio.to_thread(subprocess.run,
            ["docker", "inspect", created[0]["container_id"]], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=15)
        assert inspected.returncode != 0, (inspected.stdout, inspected.stderr)
        assert (await lease_manager.usage_snapshot())["global:all"] == 1
        await _complete_real_cleanup(lease_manager)
        assert not await lease_manager.usage_snapshot()
        assert not await lease_manager.list_cleanup_pending()
    finally:
        _copy_evidence(evidence, os.getenv("QA_JMETER_563_RESOURCE_EVIDENCE_DIR"))
        for item in docker.created:
            inspected = await asyncio.to_thread(subprocess.run,
                ["docker", "inspect", item["container_id"]], capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=15)
            if inspected.returncode == 0:
                removed = await asyncio.to_thread(subprocess.run,
                    ["docker", "rm", "--force", item["container_id"]], capture_output=True, text=True,
                    encoding="utf-8", errors="replace", timeout=15)
                assert removed.returncode == 0, (removed.stdout, removed.stderr)
