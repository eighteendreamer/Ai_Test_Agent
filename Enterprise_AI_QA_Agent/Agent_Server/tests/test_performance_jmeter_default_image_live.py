"""Actual default JMeter 5.6.3 closed-ramp and fixed-smoke acceptance."""
import asyncio
import csv
import hashlib
import json
import multiprocessing
import os
from pathlib import Path
import secrets
import shlex
import shutil
import socket
import subprocess
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from psycopg import sql

from src.application.runtime.tool_job_service import ToolJobService
from src.application.performance.engine_adapter import RunOptions
from src.application.performance.jmeter_engine_adapter import JMeterEngineAdapter
from src.application.performance.perf_runner_service import ExecutionResult, PerfRunnerService
from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.core.config import get_settings
from src.core.request_context import bind_request_context
from src.infrastructure.postgres_runtime import postgres_connect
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
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.tool_job import ToolArtifactRecord, ToolJobRecord, ToolJobStatus
from tests.test_live_resource_leases import _complete_real_cleanup, manager as live_resource_manager
from tests.test_agent_task_dispatch import Runtime as _RuntimeForArtifactApi, build_services, harness


ISOLATED_RUSTFS_IMAGE = "rustfs/rustfs@sha256:ed9210d6411d77ffceb70d94b964a3cb7d225983368bc25bebe01e995293dcc2"


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_LIVE_JMETER_563") != "1",
    reason="requires the explicitly enabled default JMeter 5.6.3 Docker image",
)


def _run_artifact_api_process(settings, host, port, started_event, stop_event):
    async def serve():
        from contextlib import asynccontextmanager

        import uvicorn
        from fastapi import FastAPI

        from src.api.routes.sessions import router as sessions_router

        _, _, session_service, _ = build_services(settings, _RuntimeForArtifactApi(), None)
        tool_jobs = ToolJobService(PostgresToolJobStore(settings))
        objects = ArtifactStorageService(settings)

        @asynccontextmanager
        async def lifespan(_app):
            started_event.set()
            try:
                yield
            finally:
                await objects.close()

        app = FastAPI(lifespan=lifespan)
        app.include_router(sessions_router, prefix="/api/v1")
        app.state.session_service = session_service
        app.state.tool_job_service = tool_jobs
        app.state.artifact_storage_service = objects
        app.state.settings = settings
        server = uvicorn.Server(uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="warning",
            access_log=False,
        ))

        async def stop_when_requested():
            while not stop_event.is_set() and not server.should_exit:
                await asyncio.sleep(0.05)
            server.should_exit = True

        shutdown_watcher = asyncio.create_task(stop_when_requested())
        try:
            await server.serve()
        finally:
            shutdown_watcher.cancel()
            await asyncio.gather(shutdown_watcher, return_exceptions=True)

    asyncio.run(serve())


def _start_artifact_api_process(settings):
    context = multiprocessing.get_context("spawn")
    started_event, stop_event = context.Event(), context.Event()
    port = _available_loopback_port()
    process = context.Process(
        target=_run_artifact_api_process,
        args=(settings, "127.0.0.1", port, started_event, stop_event),
        name=f"qa-artifact-api-{uuid4().hex[:12]}",
    )
    process.start()
    return process, started_event, stop_event, port


async def _wait_for_artifact_api_process(process, started_event, timeout_seconds=20):
    deadline = time.monotonic() + timeout_seconds
    while not started_event.is_set():
        if process.exitcode is not None:
            raise RuntimeError(f"owned artifact API process exited during startup ({process.exitcode})")
        if time.monotonic() >= deadline:
            raise TimeoutError("owned artifact API process did not complete startup within 20 seconds")
        await asyncio.sleep(0.05)


async def _stop_artifact_api_process(process, stop_event):
    stop_event.set()
    await asyncio.to_thread(process.join, 10)
    if process.is_alive():
        process.terminate()
        await asyncio.to_thread(process.join, 5)
    if process.is_alive():
        process.kill()
        await asyncio.to_thread(process.join, 5)
    if process.is_alive():
        raise RuntimeError("owned artifact API process could not be stopped")
    if process.exitcode != 0:
        raise RuntimeError(f"owned artifact API process stopped with exit code {process.exitcode}")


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

    def __init__(self, settings, *, docker_resources, artifact_storage_service=None):
        super().__init__(settings, docker_resources=docker_resources,
            artifact_storage_service=artifact_storage_service)
        self.last_execution = None

    async def _run_in_docker(self, cmd, script, name, timeout_seconds):
        self.last_execution = await super()._run_in_docker(cmd, script, name, timeout_seconds)
        return self.last_execution


def _docker_checked(arguments, *, operation, timeout=30):
    result = subprocess.run(["docker", *arguments], capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout)
    if result.returncode != 0:
        raise RuntimeError(f"Isolated RustFS {operation} failed (exit_code={result.returncode}): "
            f"stdout={result.stdout[-1000:]} stderr={result.stderr[-1000:]}")
    return result.stdout.strip()


def _available_loopback_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


async def _wait_for_loopback_port(port: int, container_name: str, *, timeout_seconds=60) -> None:
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    last_error = None
    while asyncio.get_running_loop().time() < deadline:
        status = subprocess.run(["docker", "inspect", "--format", "{{.State.Status}}", container_name],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        if status.returncode == 0 and status.stdout.strip() not in {"created", "running"}:
            raise RuntimeError(f"Isolated RustFS exited before readiness (status={status.stdout.strip()})")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=.5):
                return
        except OSError as exc:
            last_error = exc
            await asyncio.sleep(.25)
    raise TimeoutError(f"Isolated RustFS loopback endpoint did not become ready: {type(last_error).__name__}")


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


@pytest.mark.skipif(os.environ.get("RUN_LIVE_DOCKER_TESTS") != "1",
    reason="requires isolated PostgreSQL/Redis and live Docker allocation")
@pytest.mark.asyncio
async def test_default_jmeter_smoke_persists_full_objects_and_cleanup_receipt(tmp_path,
        live_resource_manager, harness):
    lease_manager, _ = live_resource_manager
    h = harness
    suffix = uuid4().hex[:16]
    container_name = f"qa-jmeter-rustfs-{suffix}"
    network_name = f"qa-jmeter-rustfs-{suffix}"
    volume_name = f"qa-jmeter-rustfs-{suffix}"
    host_port = _available_loopback_port()
    access_key = secrets.token_urlsafe(24)
    secret_key = secrets.token_urlsafe(32)
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    objects = None
    cleanup_task_id = None
    api_process = api_started_event = api_stop_event = None
    job_store = None
    container_created = network_created = volume_created = False
    artifact_uris = []
    settings = h.settings.model_copy(deep=True)
    settings.database.postgres_tool_job_table = f"qa_jmeter_jobs_{suffix}"
    settings.database.postgres_tool_artifact_table = f"qa_jmeter_artifacts_{suffix}"
    settings.orchestration.performance_runner_backend = "docker"
    settings.orchestration.resource_default_lease_seconds = 30
    settings.storage.artifact_storage_backend = "rustfs"
    settings.storage.rustfs_endpoint = f"127.0.0.1:{host_port}"
    settings.storage.rustfs_access_key = access_key
    settings.storage.rustfs_secret_key = secret_key
    settings.storage.rustfs_session_token = ""
    settings.storage.rustfs_bucket = f"qa-jmeter-{suffix}"
    settings.storage.rustfs_secure = False
    job_store = PostgresToolJobStore(settings)
    allocation_store = PostgresResourceAllocationStore(settings)
    await allocation_store.initialize()
    docker = _NetworkNoneDockerResources(settings, lease_manager=lease_manager,
        allocation_store=allocation_store)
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
    smoke = None
    run_context = {
        "project_id": f"p-jmeter-{suffix}",
        "session_id": h.session_id,
        "turn_id": f"t-jmeter-{suffix}",
        "trace_id": f"trace-jmeter-{suffix}",
        "run_id": f"r-jmeter-{suffix}",
        "run_item_id": f"i-jmeter-{suffix}",
        "attempt_id": "a-live-perf",
        "worker_id": "perf-live-rustfs",
    }
    try:
        await job_store.initialize()
        _docker_checked(["image", "inspect", ISOLATED_RUSTFS_IMAGE], operation="cached image inspection")
        network_created = bool(_docker_checked(["network", "create", network_name],
            operation="private network creation"))
        volume_created = bool(_docker_checked(["volume", "create", volume_name],
            operation="dedicated volume creation"))
        container_id = _docker_checked([
            "run", "--detach", "--rm", "--name", container_name,
            "--network", network_name,
            "--publish", f"127.0.0.1:{host_port}:9000",
            "--mount", f"type=volume,source={volume_name},target=/data",
            "--env", "RUSTFS_VOLUMES=/data",
            "--env", "RUSTFS_ADDRESS=0.0.0.0:9000",
            "--env", "RUSTFS_CONSOLE_ADDRESS=0.0.0.0:9001",
            "--env", "RUSTFS_CONSOLE_ENABLE=true",
            "--env", f"RUSTFS_ACCESS_KEY={access_key}",
            "--env", f"RUSTFS_SECRET_KEY={secret_key}",
            ISOLATED_RUSTFS_IMAGE,
        ], operation="dedicated container start")
        container_created = True
        port_bindings = json.loads(_docker_checked(["inspect", "--format",
            "{{json .HostConfig.PortBindings}}", container_name], operation="port binding inspection"))
        assert port_bindings == {"9000/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(host_port)}]}
        await _wait_for_loopback_port(host_port, container_name)
        settings.storage.rustfs_endpoint = f"127.0.0.1:{host_port}"
        objects = ArtifactStorageService(settings)
        runner = _ObservedRunner(settings, docker_resources=docker, artifact_storage_service=objects)
        (evidence / "container.json").write_text(json.dumps({
            "image": ISOLATED_RUSTFS_IMAGE,
            "container_id": container_id,
            "network": network_name,
            "network_scope": "task-owned Docker bridge; only RustFS API is published on host loopback",
            "host_binding": f"127.0.0.1:{host_port}->9000",
            "volume": volume_name,
            "bucket": settings.storage.rustfs_bucket,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        with bind_request_context(**run_context):
            smoke = await runner.run_smoke(plan, adapter.build_script(plan), adapter)
        result = runner.last_execution
        assert result is not None
        _write_text(evidence / "jmeter.stdout", result.stdout)
        _write_text(evidence / "jmeter.stderr", result.stderr)
        (evidence / "smoke.json").write_text(json.dumps(smoke.model_dump(mode="json"),
            ensure_ascii=False, indent=2), encoding="utf-8")
        assert result.exit_code == 0 and not result.timed_out, (result.stdout, result.stderr)
        assert smoke.passed, smoke.detail
        assert smoke.checked_status == [200]
        assert smoke.request_validation["status"] == "passed"
        assert smoke.evidence["status"] == "saved", smoke.evidence
        assert not smoke.evidence["missing_artifacts"]
        artifacts = smoke.evidence["artifacts"]
        assert len(artifacts) == 136
        artifact_uris.extend(item["path"] for item in artifacts)
        now = datetime.now(timezone.utc)
        job_id = f"jmeter-job-{uuid4().hex}"
        job = ToolJobRecord(
            id=job_id,
            session_id=run_context["session_id"],
            turn_id=run_context["turn_id"],
            trace_id=run_context["trace_id"],
            call_id=f"jmeter-smoke-{suffix}",
            tool_key="performance.jmeter.runner",
            tool_name="JMeter Runner smoke",
            status=ToolJobStatus.completed,
            artifact_count=len(artifacts),
            summary="Default JMeter smoke originals",
            created_at=now,
            updated_at=now,
            completed_at=now,
        )
        await job_store.save_job(job)
        artifact_records = []
        for artifact in artifacts:
            record = ToolArtifactRecord(
                id=f"jmeter-artifact-{uuid4().hex}",
                tool_job_id=job_id,
                session_id=run_context["session_id"],
                turn_id=run_context["turn_id"],
                trace_id=run_context["trace_id"],
                tool_key=job.tool_key,
                artifact_type="performance_runner_evidence",
                label=Path(artifact["relative_path"]).name,
                path=artifact["path"],
                created_at=now,
                metadata={
                    "filename": Path(artifact["relative_path"]).name,
                    "relative_path": artifact["relative_path"],
                    "sha256": artifact["sha256"],
                    "size_bytes": artifact["size_bytes"],
                },
            )
            await job_store.save_artifact(record)
            artifact_records.append(record)
        for expected in artifact_records:
            persisted = await job_store.get_artifact(expected.id)
            assert persisted is not None
            assert (persisted.id, persisted.tool_job_id, persisted.session_id, persisted.turn_id,
                persisted.trace_id, persisted.tool_key, persisted.path) == (
                expected.id, expected.tool_job_id, expected.session_id, expected.turn_id,
                expected.trace_id, expected.tool_key, expected.path)
            assert {key: persisted.metadata[key] for key in expected.metadata} == expected.metadata
        round_trips = []
        for artifact in artifacts:
            loaded = await objects.read_object_uri(artifact["path"])
            content = loaded["content"]
            assert len(content) == artifact["size_bytes"], artifact["relative_path"]
            assert hashlib.sha256(content).hexdigest() == artifact["sha256"], artifact["relative_path"]
            round_trips.append({"relative_path": artifact["relative_path"],
                "size_bytes": len(content), "sha256": artifact["sha256"]})
        manifest_artifact = next(item for item in artifacts
            if item["relative_path"] == "execution-manifest.json")
        manifest = json.loads((await objects.read_object_uri(manifest_artifact["path"]))["content"])
        assert manifest["schema"] == "performance-execution-v1"
        assert manifest["owner"] == {name: run_context[name] for name in
            ("project_id", "session_id", "turn_id", "trace_id", "run_id", "run_item_id", "attempt_id")}
        assert len(manifest["artifacts"]) == len(artifacts) - 1
        manifest_files = {item["relative_path"]: (item["sha256"], item["size_bytes"])
            for item in manifest["artifacts"]}
        stored_files = {item["relative_path"]: (item["sha256"], item["size_bytes"])
            for item in artifacts if item["relative_path"] != "execution-manifest.json"}
        assert manifest_files == stored_files
        (evidence / "round-trips.json").write_text(json.dumps(round_trips,
            ensure_ascii=False, indent=2), encoding="utf-8")

        api_process, api_started_event, api_stop_event, api_port = _start_artifact_api_process(settings)
        await _wait_for_artifact_api_process(api_process, api_started_event)
        first_record = artifact_records[0]
        async with httpx.AsyncClient(timeout=httpx.Timeout(30)) as client:
            first_response = await client.get(
                f"http://127.0.0.1:{api_port}/api/v1/sessions/"
                f"{first_record.session_id}/artifacts/{first_record.id}/content")
        assert first_response.status_code == 200, first_response.text[:500]
        assert len(first_response.content) == first_record.metadata["size_bytes"]
        assert hashlib.sha256(first_response.content).hexdigest() == first_record.metadata["sha256"]
        api_pid_before_restart = api_process.pid
        await _stop_artifact_api_process(api_process, api_stop_event)
        api_process = api_started_event = api_stop_event = None

        before_restart = json.loads(_docker_checked(["inspect", "--format", "{{json .State}}", container_name],
            operation="pre-restart state inspection"))
        await objects.close()
        objects = ArtifactStorageService(settings)
        restart_output = _docker_checked(["restart", container_name],
            operation="owned container restart", timeout=30)
        after_restart = json.loads(_docker_checked(["inspect", "--format", "{{json .State}}", container_name],
            operation="post-restart state inspection"))
        assert after_restart["Status"] == "running"
        assert after_restart["StartedAt"] != before_restart["StartedAt"]
        await _wait_for_loopback_port(host_port, container_name)
        restart_round_trips = []
        for artifact in artifacts:
            loaded = await objects.read_object_uri(artifact["path"])
            content = loaded["content"]
            assert len(content) == artifact["size_bytes"], artifact["relative_path"]
            assert hashlib.sha256(content).hexdigest() == artifact["sha256"], artifact["relative_path"]
            restart_round_trips.append({"relative_path": artifact["relative_path"],
                "size_bytes": len(content), "sha256": artifact["sha256"]})
        assert restart_round_trips == round_trips
        (evidence / "container-restart.json").write_text(json.dumps({
            "container_name": container_name,
            "volume": volume_name,
            "restart_output": restart_output,
            "before_started_at": before_restart["StartedAt"],
            "after_started_at": after_restart["StartedAt"],
            "status": after_restart["Status"],
        }, ensure_ascii=False, indent=2), encoding="utf-8")
        (evidence / "restart-round-trips.json").write_text(json.dumps(restart_round_trips,
            ensure_ascii=False, indent=2), encoding="utf-8")

        api_process, api_started_event, api_stop_event, api_port = _start_artifact_api_process(settings)
        await _wait_for_artifact_api_process(api_process, api_started_event)
        api_downloads = []
        async with httpx.AsyncClient(timeout=httpx.Timeout(30)) as client:
            for record, artifact in zip(artifact_records, artifacts, strict=True):
                response = await client.get(
                    f"http://127.0.0.1:{api_port}/api/v1/sessions/"
                    f"{record.session_id}/artifacts/{record.id}/content"
                )
                assert response.status_code == 200, (
                    artifact["relative_path"], response.status_code, response.text[:500]
                )
                assert len(response.content) == artifact["size_bytes"], artifact["relative_path"]
                assert hashlib.sha256(response.content).hexdigest() == artifact["sha256"], artifact["relative_path"]
                api_downloads.append({
                    "relative_path": artifact["relative_path"],
                    "status_code": response.status_code,
                    "size_bytes": len(response.content),
                    "sha256": artifact["sha256"],
                })
        assert len(api_downloads) == len(artifacts)
        api_pid_after_restart = api_process.pid
        assert api_pid_before_restart != api_pid_after_restart
        await _stop_artifact_api_process(api_process, api_stop_event)
        api_process = api_started_event = api_stop_event = None
        (evidence / "api-downloads.json").write_text(json.dumps(api_downloads,
            ensure_ascii=False, indent=2), encoding="utf-8")
        (evidence / "api-process-restart.json").write_text(json.dumps({
            "host": "127.0.0.1",
            "api_pid_before_rustfs_restart": api_pid_before_restart,
            "api_pid_after_rustfs_restart": api_pid_after_restart,
            "first_process_download_status": first_response.status_code,
            "post_restart_download_count": len(api_downloads),
            "post_restart_status_counts": {"200": len(api_downloads)},
            "backing_records": "PostgreSQL SessionRecord and ToolArtifactRecord",
        }, ensure_ascii=False, indent=2), encoding="utf-8")

        entries = [json.loads(fields["payload"]) for _, fields in
            await lease_manager._client.xrange(lease_manager._cleanup_stream)]
        assert len(entries) == 1
        cleanup_task_id = entries[0]["task_id"]
        await _complete_real_cleanup(lease_manager, retain_receipt=True)
        assert not await lease_manager.usage_snapshot()
        assert not await lease_manager.list_cleanup_pending()
        created = docker.created
        assert len(created) == 1 and docker.network_modes == ["none"]
        inspected = await asyncio.to_thread(subprocess.run,
            ["docker", "inspect", created[0]["container_id"]], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=15)
        assert inspected.returncode != 0, (inspected.stdout, inspected.stderr)
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("SELECT status, record FROM {} WHERE task_id = %s").format(
                sql.Identifier(settings.database.postgres_resource_cleanup_table)), (cleanup_task_id,))
            receipt = cur.fetchone()
        assert receipt is not None and receipt["status"] == "completed"
        assert receipt["record"]["attempt_id"] == run_context["attempt_id"]
        (evidence / "receipt.json").write_text(json.dumps({
            "task_id": cleanup_task_id,
            "status": receipt["status"],
            "attempt_id": receipt["record"]["attempt_id"],
            "artifact_count": len(artifacts),
            "round_trip_count": len(round_trips),
            "restart_round_trip_count": len(restart_round_trips),
            "api_download_count": len(api_downloads),
            "smoke_passed": smoke.passed,
            "checked_status": smoke.checked_status,
        }, ensure_ascii=False, indent=2), encoding="utf-8")
    finally:
        cleanup_errors = []
        if api_process is not None:
            try:
                await _stop_artifact_api_process(api_process, api_stop_event)
            except Exception as exc:
                cleanup_errors.append(f"owned API process cleanup failed ({type(exc).__name__})")
        if objects is not None:
            for uri in artifact_uris:
                try:
                    await objects.delete_object_uri(uri)
                    if await objects.read_object_uri_if_exists(uri) is not None:
                        cleanup_errors.append("an owned RustFS artifact remained after deletion")
                except Exception as exc:
                    cleanup_errors.append(f"owned RustFS artifact cleanup failed ({type(exc).__name__})")
            try:
                await objects.close()
            except Exception as exc:
                cleanup_errors.append(f"owned RustFS client close failed ({type(exc).__name__})")
        if cleanup_task_id:
            try:
                with postgres_connect(settings) as conn, conn.cursor() as cur:
                    cur.execute(sql.SQL("DELETE FROM {} WHERE task_id = %s").format(
                        sql.Identifier(settings.database.postgres_resource_cleanup_table)), (cleanup_task_id,))
            except Exception as exc:
                cleanup_errors.append(f"owned PostgreSQL cleanup receipt deletion failed ({type(exc).__name__})")
        if job_store is not None:
            try:
                with postgres_connect(settings) as conn, conn.cursor() as cur:
                    cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(
                        sql.Identifier(settings.database.postgres_tool_artifact_table)))
                    cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(
                        sql.Identifier(settings.database.postgres_tool_job_table)))
            except Exception as exc:
                cleanup_errors.append(f"owned PostgreSQL ToolJob table cleanup failed ({type(exc).__name__})")
        if container_created:
            removed = subprocess.run(["docker", "rm", "--force", container_name],
                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
            if removed.returncode != 0 and "No such container" not in removed.stderr:
                cleanup_errors.append(f"owned RustFS container removal failed: {removed.stderr[-1000:]}")
        if volume_created:
            try:
                _docker_checked(["volume", "rm", volume_name], operation="owned volume cleanup")
            except Exception as exc:
                cleanup_errors.append(f"owned RustFS volume removal failed ({type(exc).__name__})")
        if network_created:
            try:
                _docker_checked(["network", "rm", network_name], operation="owned network cleanup")
            except Exception as exc:
                cleanup_errors.append(f"owned RustFS network removal failed ({type(exc).__name__})")
        if cleanup_errors:
            raise RuntimeError("Owned live-test resource cleanup incomplete: " + "; ".join(cleanup_errors))
