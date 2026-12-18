"""Real main lifespan under the resolver boundary observed in §506."""
import json
import os
import subprocess
from time import monotonic
from uuid import uuid4

import httpx
import pytest

from performance_live_fixture import cached_k6_image
from test_execution_worker_cli import child_environment, free_port, isolated_runtime, wait_api
from src.application.performance.engine_adapter import RunOptions
from src.application.performance.k6_engine_adapter import K6EngineAdapter
from src.modes.performance_testing_mode.plan_state import PerfPlan, PerfRun, PerfTarget, PerfWorkloadConfig, SLAConfig
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser


@pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="independent main with isolated PostgreSQL/MySQL/Redis and local RustFS")
@pytest.mark.asyncio
async def test_real_main_starts_without_performance_dns_or_interface_inventory(tmp_path):
    async with isolated_runtime(tmp_path) as (settings, processes, _, _, _):
        settings.orchestration.performance_default_engine = "k6"
        settings.orchestration.performance_rewrite_localhost = True
        processes.env = child_environment(settings)
        # Fault injection at the recorded socket boundary; all normal database
        # name resolution, main wiring, lifespan and the 50-second gate remain.
        bootstrap = """
import socket, sys, time
from pathlib import Path
from threading import Thread
import psutil
def forbidden(*args, **kwargs):
    print('unused_performance_host_discovery_attempted', flush=True)
    raise RuntimeError('unused performance mode entered host discovery')
socket.getfqdn = forbidden
psutil.net_if_addrs = forbidden
print('performance_host_discovery_fault_installed', flush=True)
import uvicorn
server = uvicorn.Server(uvicorn.Config('src.main:app', host='127.0.0.1', port=int(sys.argv[1])))
def stop_when_requested():
    while not Path(sys.argv[2]).exists():
        time.sleep(.05)
    server.should_exit = True
Thread(target=stop_when_requested, daemon=True).start()
server.run()
"""
        started = monotonic()
        port = free_port()
        stop = tmp_path / "stop-main"
        api = processes.start("host-discovery-api", "-c", bootstrap, str(port), str(stop.resolve()))
        async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}/api/v1", timeout=5) as client:
            await wait_api(client, api)
            response = await client.get("/health/live")
            assert response.status_code == 200
            evidence = {"status_code": response.status_code, "response": response.json(),
                "startup_seconds": monotonic() - started, "startup_gate_seconds": 50,
                "default_engine": "k6", "rewrite_localhost": True,
                "scope": "real main lifespan; injected getfqdn/interface fault; no model or domain request"}
            (tmp_path / "host-startup.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        # Processes.stop uses TerminateProcess on Windows; request the real
        # Uvicorn lifecycle exit before asserting graceful resource shutdown.
        stop.write_text("stop", encoding="utf-8")
        assert await processes.wait(api, timeout=15) == 0
        stdout = (tmp_path / "host-discovery-api.stdout").read_text(encoding="utf-8")
        assert "performance_host_discovery_fault_installed" in stdout
        assert "unused_performance_host_discovery_attempted" not in stdout
        stderr = (tmp_path / "host-discovery-api.stderr").read_text(encoding="utf-8")
        assert "Application startup complete" in stderr
        assert "Application shutdown complete" in stderr


@pytest.mark.skipif(os.getenv("RUN_LIVE_DOCKER_PERF_MEASUREMENT") != "1",
    reason="cached k6/http-echo images; private Docker target with no published ports")
def test_cached_k6_compiles_private_target_without_dns_and_keeps_original_metrics(tmp_path, monkeypatch):
    import socket

    commands = []

    def observed(*args, timeout=30):
        try:
            result = subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            def decoded(value):
                return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else value
            commands.append({"args": args, "exit_code": None, "error_type": type(exc).__name__,
                "stdout": decoded(exc.stdout), "stderr": decoded(exc.stderr)})
            (tmp_path / "docker.json").write_text(json.dumps(commands, indent=2), encoding="utf-8")
            raise
        commands.append({"args": args, "exit_code": result.returncode,
            "stdout": result.stdout, "stderr": result.stderr})
        (tmp_path / "docker.json").write_text(json.dumps(commands, indent=2), encoding="utf-8")
        return result

    def docker(*args, timeout=30):
        result = observed(*args, timeout=timeout)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    # Freeze cached image IDs before launching; docker run must never pull.
    k6 = cached_k6_image(observed)
    target_image = docker("image", "inspect", "hashicorp/http-echo:1.0.0", "--format", "{{.Id}}")
    assert k6.startswith("sha256:") and target_image.startswith("sha256:")
    target = "qa-host-discovery-target-" + uuid4().hex[:12]
    engine = "qa-host-discovery-k6-" + uuid4().hex[:12]
    try:
        docker("run", "--detach", "--rm", "--pull=never", "--name", target, target_image, "-text", "owned-host-discovery")
        info, = json.loads(docker("inspect", target))
        assert info["State"]["Running"] and not info["HostConfig"]["PortBindings"]
        address = next(iter(info["NetworkSettings"]["Networks"].values()))["IPAddress"]
        assert address

        def forbidden(*args, **kwargs):
            raise RuntimeError("script compilation must not resolve host DNS")

        monkeypatch.setattr(socket, "getfqdn", forbidden)
        monkeypatch.setattr(socket, "getaddrinfo", forbidden)
        url = f"http://{address}:5678/"
        plan = PerfPlan(plan_id="host-discovery", run_intent="regression",
            targets=[PerfTarget(name="private-owned", url=url)],
            workload=PerfWorkloadConfig(model="closed", mode="constant_vus", virtual_users=1,
                hold_seconds=2, think_time_ms=50), sla=SLAConfig(p99_ms=10000, error_rate=.1))
        original = plan.model_dump(mode="json")
        adapter = K6EngineAdapter(image=k6)
        script = adapter.build_script(plan)
        assert url in script.script_content and "host.docker.internal" not in script.script_content
        (tmp_path / script.filename).write_text(script.script_content, encoding="utf-8")
        command = adapter.run_command(script, RunOptions(timeout_seconds=30))
        # Match PerfRunnerService._run_in_docker: EngineCommand includes the
        # executable, so the image's existing k6 entrypoint must be cleared.
        docker("run", "--rm", "--pull=never", "--entrypoint=", "--name", engine,
            "-v", str(tmp_path.resolve()) + ":/work", "-w", command.workdir,
            command.image, *command.command)
        raw = adapter.parse_results((tmp_path / "summary.json").read_text(encoding="utf-8"))
        report = PerfReportBuilder().build(PerfResultParser().parse(raw), plan,
            PerfRun(run_id="host-discovery", status="completed", engine_thresholds=raw.thresholds))
        assert raw.samples > 0 and raw.error_rate == 0 and raw.throughput_tps > 0
        assert all(value is not None and value > 0 for value in (raw.p50_ms, raw.p95_ms, raw.p99_ms))
        assert report.verdict == "pass" and report.sla_result.passed is True
        assert plan.model_dump(mode="json") == original
        (tmp_path / "report.json").write_text(report.model_dump_json(indent=2), encoding="utf-8")
    finally:
        # Exact UUID names identify only this test's containers, including a
        # timed-out engine. No shared service or historical failure is removed.
        for name in (engine, target):
            if docker("ps", "-a", "--filter", "name=^/" + name + "$", "--format", "{{.Names}}"):
                docker("rm", "--force", name)
            assert not docker("ps", "-a", "--filter", "name=^/" + name + "$", "--format", "{{.Names}}")
