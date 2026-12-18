from __future__ import annotations

import json
import subprocess

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes.docker import router as docker_router
from src.application import docker_management_service
from src.application.docker_management_service import (
    DockerCommandError,
    DockerManagementService,
    DockerUnavailableError,
)
from src.core.config import Settings
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        (AttributeError("private Docker service field"), 500),
        (DockerCommandError("private Docker command stderr", exit_code=1), 502),
        (RuntimeError("private service runtime error"), 500),
        (ValueError("invalid image reference"), 400),
        (DockerUnavailableError("Docker unavailable"), 503),
    ],
)
async def test_docker_pull_reports_internal_failures_as_server_errors(
    failure: Exception,
    expected_status: int,
) -> None:
    class DockerService:
        async def pull_image(self, image: str):
            raise failure

    app = FastAPI()
    app.state.docker_management_service = DockerService()
    app.include_router(docker_router, prefix="/api/v1")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.post("/api/v1/docker/images/pull", json={"image": "example/image:latest"})

    assert response.status_code == expected_status
    if expected_status in {500, 502}:
        assert str(failure) not in response.text


@pytest.mark.asyncio
async def test_docker_cli_failure_has_explicit_command_error_type(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(docker_management_service.shutil, "which", lambda _: "docker-test")
    monkeypatch.setattr(
        docker_management_service.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 23, "", "injected CLI failure"),
    )
    service = DockerManagementService(Settings())

    with pytest.raises(DockerCommandError) as caught:
        await service._run(["image", "pull", "example/image:latest"], timeout=1)

    assert caught.value.exit_code == 23


@pytest.mark.asyncio
@pytest.mark.parametrize("output,code,expected", [("", 0, False), ("a" * 64 + "\n", 0, True),
    ("a" * 12, 0, None), ("b" * 64, 0, None), ("a" * 64 + "\n" + "a" * 64, 0, None), ("", 1, None)])
async def test_container_absence_query_requires_success_and_exact_identity(monkeypatch, output, code, expected):
    calls = []
    monkeypatch.setattr(docker_management_service.shutil, "which", lambda _: "docker-test")
    def run(args, **kwargs):
        calls.append(args)
        return subprocess.CompletedProcess(args, code, output, "private-query-error" if code else "")
    monkeypatch.setattr(docker_management_service.subprocess, "run", run)
    service = DockerManagementService(Settings())
    if expected is None:
        with pytest.raises(DockerCommandError):
            await service.container_exists("a" * 64)
    else:
        assert await service.container_exists("a" * 64) is expected
    assert calls == [["docker-test", "ps", "--all", "--no-trunc", "--filter", f"id={'a' * 64}", "--format", "{{.ID}}"]]


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["", "a" * 12, "reusable-container-name"])
async def test_container_absence_query_never_uses_a_mutable_target(monkeypatch, target):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("invalid identity must not reach Docker")
    monkeypatch.setattr(docker_management_service.subprocess, "run", unexpected)
    with pytest.raises(ValueError, match="full container ID"):
        await DockerManagementService(Settings()).container_exists(target)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "nonzero", "probe_nonzero"])
async def test_docker_inventory_failure_has_safe_diagnostics(monkeypatch, caplog, failure):
    # The live JMeter cleanup failed before claim in inventory, but its CLI only
    # exposed DockerCommandError. Distinguish these causes without logging raw IO.
    calls = []
    private = "private-docker-command-output"
    monkeypatch.setattr(docker_management_service.shutil, "which", lambda _: "docker-test")
    def run(args, **kwargs):
        calls.append((args, kwargs))
        if failure == "timeout":
            raise subprocess.TimeoutExpired(args, kwargs["timeout"], output=private, stderr=private)
        return subprocess.CompletedProcess(args, 23, private, private)
    monkeypatch.setattr(docker_management_service.subprocess, "run", run)
    service = DockerManagementService(Settings())
    args = ["ps", "-a", "--no-trunc", "--format", "{{json .}}"]
    if failure == "probe_nonzero":
        assert (await service._run(args, timeout=30, check=False)).returncode == 23
    else:
        with pytest.raises(DockerCommandError) as caught:
            await service.list_containers()
        assert caught.value.exit_code == (None if failure == "timeout" else 23)
    assert len(calls) == 1 and calls[0][0] == ["docker-test", *args]
    assert calls[0][1]["timeout"] == 30 and calls[0][1]["capture_output"] is True
    records = [record for record in caplog.records if record.getMessage() == "docker_command_failed"]
    if failure == "probe_nonzero":
        assert not records  # A caller's explicit probe retains its existing semantics.
        return
    assert len(records) == 1
    record = records[0]
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    diagnostics = json.loads(rendered.split(" diagnostics=", 1)[1])
    assert diagnostics["docker_operation"] == "ps"
    assert diagnostics["docker_failure_reason"] == ("timeout" if failure == "timeout" else "nonzero_exit")
    assert diagnostics["docker_exit_code"] == (None if failure == "timeout" else 23)
    assert diagnostics["docker_timeout_seconds"] == 30
    assert diagnostics["error_type"] == "DockerCommandError"
    assert private not in rendered and private not in caplog.text
    assert "{{json .}}" not in rendered and not record.exc_info


@pytest.mark.asyncio
@pytest.mark.parametrize("scope", ["bound", "unbound", "reconcile"])
async def test_cleanup_inventory_avoids_unrelated_snapshot_usage(monkeypatch, scope):
    from dataclasses import replace
    from src.runtime.docker_resource_cleanup import DockerResourceCleanup
    from tests.test_resource_cleanup_worker import Manager, expired_lease

    # §1395: the full JSON formatter requested size=1 and Docker failed while
    # walking an unrelated RustFS temporary directory. Never retry a failed ps.
    failure = "snapshotter.Usage failed for " + "c" * 64 + ": lstat /data/.rustfs.sys/tmp/owned: no such file or directory"
    commands = []
    monkeypatch.setattr(docker_management_service.shutil, "which", lambda _: "docker-test")

    def run(args, **kwargs):
        commands.append(args)
        assert args[1] == "ps"
        if "{{json .}}" in args:
            return subprocess.CompletedProcess(args, 1, "", failure)
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(docker_management_service.subprocess, "run", run)
    lease = replace(expired_lease("docker", "slot"), allocation_id="b" * 32)
    identity = "a" * 64
    manager = Manager()

    class Allocations:
        async def get_many(self, ids, *, namespace):
            assert ids == [lease.allocation_id] and namespace == manager.namespace
            return {lease.allocation_id: {"allocation_id": lease.allocation_id, "lease_namespace": namespace,
                "lease_record": lease.__dict__, "container_id": identity if scope == "bound" else None}}

    cleanup = DockerResourceCleanup(Settings(), allocations=Allocations(), namespace=manager.namespace)
    if scope == "reconcile":
        assert await cleanup.reconcile(manager) == 0
        expected = "label=qa.lease_namespace=" + manager.namespace
    else:
        await cleanup(replace(lease, external_resource_id=identity if scope == "bound" else None))
        expected = "id=" + identity if scope == "bound" else "label=qa.allocation_id=" + lease.allocation_id
    command, = commands
    assert command[:-1] == ["docker-test", "ps", "-a", "--no-trunc", "--filter", expected, "--format"]
    assert command[-1] == '{"ID":{{json .ID}},"Names":{{json .Names}},"Labels":{{json .Labels}}}'


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["truncated", "mixed", "array", "missing", "short", "no_labels", "no_name"])
async def test_invalid_docker_inventory_cannot_authorize_cleanup_or_partial_overview(monkeypatch, caplog, damage):
    from src.runtime.docker_resource_cleanup import DockerResourceCleanup
    from src.runtime.resource_cleanup_worker import ResourceCleanupTaskHandler
    from tests.test_resource_cleanup_worker import Manager, ReceiptStore, expired_lease

    # Sanitized docker ps -a --no-trunc row. A successful exit alone cannot
    # certify absence when a line was truncated or its identity was lost.
    private = "private-command-argument"
    row = {"ID": "a" * 64, "Names": "owned", "Labels": "", "Command": private}
    valid = json.dumps(row)
    broken = {"truncated": valid[:-1], "mixed": valid + "\n" + valid[:-1], "array": "[]",
        "missing": "{}", "short": json.dumps({**row, "ID": "a" * 12}),
        "no_labels": json.dumps({**row, "Labels": None}), "no_name": json.dumps({**row, "Names": ""})}[damage]
    commands = []

    async def run(args, *, timeout, check=True):
        commands.append(args[0])
        assert args[0] in {"ps", "image", "--version", "info"}
        return subprocess.CompletedProcess(args, 0, broken if args[0] == "ps" else "", "")

    service = DockerManagementService(Settings())
    monkeypatch.setattr(service, "_run", run)
    monkeypatch.setattr(docker_management_service.shutil, "which", lambda _: "docker-test")
    manager, store = Manager(), ReceiptStore()
    callback = DockerResourceCleanup(Settings(), docker=service)
    handler = ResourceCleanupTaskHandler(store, {"docker": callback}, manager=manager)
    with pytest.raises(DockerCommandError) as caught:
        await handler.execute(expired_lease("docker", "slot", "b" * 64), task_id="fixture-inventory")
    assert store.statuses == ["failed"] and manager.finalized == [] and commands == ["ps"]
    assert private not in str(caught.value)
    assert any(getattr(r, "docker_failure_reason", None) == "invalid_inventory" for r in caplog.records)
    app = FastAPI()
    app.state.docker_management_service = service
    app.include_router(docker_router, prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test") as client:
        response = await client.get("/api/v1/docker/overview")
    assert response.status_code == 502 and response.json() == {"detail": "Docker command failed."}
    assert private not in response.text and private not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("empty", [False, True])
async def test_docker_inventory_keeps_complete_rows_and_empty_success(monkeypatch, empty):
    row = {"ID": "a" * 64, "Names": "owned", "Labels": "", "Command": "first\u2028second"}
    output = "" if empty else json.dumps(row, ensure_ascii=False) + "\r\n"

    async def run(args, *, timeout):
        return subprocess.CompletedProcess(args, 0, output, "")

    service = DockerManagementService(Settings())
    monkeypatch.setattr(service, "_run", run)
    containers = await service.list_containers()
    assert [(c["id"], c["command"]) for c in containers] == ([] if empty else [(row["ID"], row["Command"])])
