"""Shared observation of formal cleanup receipts in performance live fixtures."""
import asyncio
import json
import re
import subprocess
import time

from psycopg import sql

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.docker_resource_manager import DockerCommandTimeout, DockerResourceManager
from src.application.performance.jmeter_engine_adapter import JMeterEngineAdapter


def _local_docker(*args):
    return subprocess.run(["docker", *args], capture_output=True, text=True, encoding="utf-8", timeout=30)


def offline_performance_command(args):
    """Keep the live engine and MockTargetRunner creates inside this host."""
    if args[0] != "create":
        return args
    command = ["create", "--pull=never", *args[1:]]
    if "-p" in command:
        index = command.index("-p") + 1
        assert re.fullmatch(r"[0-9]+:5678", command[index]), command[index]
        command[index] = "127.0.0.1:" + command[index]
    return command


class ObservedPerformanceDocker(DockerResourceManager):
    """Keep live engine commands with their original cleanup identities."""

    def __init__(self, settings, *, evidence, commands):
        super().__init__(settings)
        self.path = evidence / "docker-commands.json"
        self.commands = commands

    async def _command(self, args, *, timeout):
        args = offline_performance_command(args)
        started = time.monotonic()
        try:
            result = await super()._command(args, timeout=timeout)
        except DockerCommandTimeout as exc:
            # Partial streams belong to the original execution evidence.
            self._record(args, timeout, started, exit_code=None, timed_out=True,
                         stdout_bytes=len(exc.stdout.encode()), stderr_bytes=len(exc.stderr.encode()))
            raise
        self._record(args, timeout, started, exit_code=result[0], timed_out=False, stdout=result[1], stderr=result[2])
        return result

    def _record(self, args, timeout, started, **outcome):
        self.commands.append({"args": args, "timeout_seconds": timeout, "started_monotonic": started,
                              "elapsed_seconds": time.monotonic() - started, **outcome})
        self.path.write_text(json.dumps(self.commands, ensure_ascii=False, indent=2, default=str), encoding="utf-8")


def cached_k6_image(docker=_local_docker, *, version_evidence=None):
    """Verify the §473 k6 binary offline, then run the inspected immutable ID."""
    selected = "grafana/k6:2.2.0"
    result = docker("image", "inspect", selected, "--format", "{{.Id}}")
    identity = result.stdout.strip()
    assert result.returncode == 0 and re.fullmatch(r"sha256:[0-9a-f]{64}", identity), (
        "invalid cached k6 identity", selected, result.stdout, result.stderr)
    version = docker("run", "--rm", "--pull=never", "--network", "none", identity, "version")
    assert version.returncode == 0 and version.stdout.startswith("k6 v2.2.0 (commit/00a9a1b7f5,"), (
        "unexpected k6 version", identity, version.stdout, version.stderr)
    if version_evidence is not None:
        version_evidence.write_text(json.dumps({"image": identity, "version": version.stdout}, indent=2),
                                    encoding="utf-8")
    return identity


def cached_jmeter_adapter(image=""):
    """Freeze the existing default image's local ID; never fetch an image.

    Reference: test_performance_jmeter_default_image_live's cached inspection
    and --pull=never. A stale local ID is not the production version contract;
    select the production default before freezing the currently cached ID.
    """
    selected = image or JMeterEngineAdapter.default_image
    result = subprocess.run(["docker", "image", "inspect", selected, "--format", "{{.Id}}"],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, ("JMeter acceptance requires the selected cached image", selected,
        result.stdout, result.stderr)
    identity = result.stdout.strip()
    assert identity.startswith("sha256:") and len(identity) == 71
    return JMeterEngineAdapter(image=identity)


async def wait_cleanup_receipts(settings, child, *, expected_count, evidence, timeout_seconds=60):
    # Reuse the existing live fixtures' bounded wait. Failed commands remain
    # failed even when a later target query authorizes quota finalization.
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        assert child.poll() is None, "production cleanup Worker exited before durable receipt"
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            table = settings.database.postgres_resource_cleanup_table
            cur.execute("SELECT to_regclass(%s) AS existing", (table,))
            if cur.fetchone()["existing"]:
                cur.execute(sql.SQL("SELECT * FROM {} ORDER BY task_id").format(sql.Identifier(table)))
                receipts = [dict(row) for row in cur.fetchall()]
                evidence.write_text(json.dumps(receipts, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                failed = [row for row in receipts if row["status"] in {"failed", "skipped"}]
                assert not failed, "cleanup receipt failed: " + "; ".join(
                    f"task_id={row['task_id']} status={row['status']} error_type={row['error_type']}" for row in failed)
                if len(receipts) == expected_count and all(row["status"] == "completed" for row in receipts):
                    return receipts
        await asyncio.sleep(.2)
    raise TimeoutError(f"durable cleanup receipts missing: expected={expected_count}; see {evidence.name}")
