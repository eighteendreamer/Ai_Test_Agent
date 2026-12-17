from __future__ import annotations

from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest


def test_restore_manifest_cli_requires_explicit_restore_targets(tmp_path: Path):
    result = subprocess.run(
        [sys.executable, "-m", "src.cli.framework_backup_restore", "--help"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        timeout=30,
    )

    assert result.returncode == 0, (result.stdout, result.stderr)
    assert all(
        value in result.stdout
        for value in (
            b"--manifest",
            b"--postgres-database",
            b"--mysql-database",
            b"--mysql-client-options",
            b"--redis-database",
            b"--postgres-docker-container",
            b"--postgres-docker-port",
            b"--mysql-docker-container",
            b"--runner-destination-root",
            b"--runner-artifact-destinations",
            b"--local-file-destination-root",
            b"--local-artifact-destinations",
            b"--require-quiescence",
            b"--require-retention-complete",
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("with_work", [False, True])
async def test_paired_inventory_forwards_the_isolated_port_before_starting_any_client(monkeypatch, tmp_path, with_work):
    from tests.test_framework_postgres_inventory_backup import test_paired_dump_cli_publishes_matching_snapshot_metadata

    class Captured(Exception):
        pass

    def intercept(args, **kwargs):
        assert args[2] == "src.cli.framework_database_backup_inventory"
        assert args[args.index("--postgres-docker-container") + 1] == "fixture-tools"
        assert "--postgres-docker-port" in args
        assert args[args.index("--postgres-docker-port") + 1] == "55440"
        assert ("--include-work-activity" in args) is with_work
        raise Captured

    monkeypatch.setenv("FRAMEWORK_BACKUP_POSTGRES_CONTAINER", "fixture-tools")
    monkeypatch.setenv("FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT", "55440")
    monkeypatch.setattr(subprocess, "run", intercept)
    config = SimpleNamespace(postgres_database="fixture", model_dump_json=lambda: "{}")
    sample = SimpleNamespace(h=SimpleNamespace(settings=SimpleNamespace(database=config, deep_agents=config)))
    with pytest.raises(Captured):
        await test_paired_dump_cli_publishes_matching_snapshot_metadata(sample, None, None, tmp_path, with_work)


@pytest.mark.parametrize("port", [None, "55440"])
def test_backup_harness_container_options_are_paired_across_clis(monkeypatch, port):
    from tests.test_framework_postgres_backup import backup_cli_options

    monkeypatch.delenv("FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT", raising=False)
    monkeypatch.delenv("FRAMEWORK_BACKUP_POSTGRES_CONTAINER", raising=False)
    monkeypatch.setenv("FRAMEWORK_BACKUP_MYSQL_CONTAINER", "mysql-tools")
    if port:
        monkeypatch.setenv("FRAMEWORK_BACKUP_POSTGRES_INTERNAL_PORT", port)
    mysql = ["--mysql-docker-container", "mysql-tools"]
    assert backup_cli_options("postgres") == backup_cli_options("inventory") == []
    assert backup_cli_options("restore") == mysql
    monkeypatch.setenv("FRAMEWORK_BACKUP_POSTGRES_CONTAINER", "pg-tools")
    pg = ["--postgres-docker-container", "pg-tools", "--postgres-docker-port", port or "5432"]
    assert backup_cli_options("postgres") == ["--docker-container", "pg-tools", "--docker-port", port or "5432"]
    assert backup_cli_options("inventory") == pg
    assert backup_cli_options("restore") == pg + mysql


def test_native_postgres_command_binds_selected_container_port(monkeypatch):
    import src.cli.framework_postgres_backup as cli

    monkeypatch.setattr(cli.shutil, "which", lambda executable: "C:/tools/docker.exe")
    assert cli.native_postgres_command("pg_dump", "existing-tools", container_port=15432) == (
        "C:/tools/docker.exe", "exec", "--interactive", "--env", "PGPORT=15432",
        "--env", "PGHOST", "--env", "PGUSER", "--env", "PGPASSWORD", "--env", "PGDATABASE",
        "--env", "PGCONNECT_TIMEOUT", "existing-tools", "pg_dump")
    with pytest.raises(ValueError, match="between 1 and 65535"):
        cli.native_postgres_command("pg_dump", "existing-tools", container_port=0)


@pytest.mark.asyncio
@pytest.mark.parametrize(("container", "port"), [(None, 5432), ("existing-tools", 5432), ("existing-tools", 55440)])
async def test_restore_manifest_cli_binds_explicit_targets(monkeypatch, tmp_path: Path, container, port):
    import src.cli.framework_backup_restore as cli

    class Settings:
        def __init__(self):
            self.database = SimpleNamespace(
                redis_url="redis://127.0.0.1:6379/2",
                postgres_database="configured-pg",
                mysql_database="configured-mysql",
            )

        def model_copy(self, **_kwargs):
            return self

    class RedisClient:
        connection_pool = SimpleNamespace(connection_kwargs={"db": 2})

        async def aclose(self):
            self.closed = True

    class Storage:
        async def close(self):
            self.closed = True

    captured = {}

    monkeypatch.setattr(cli, "get_settings", lambda: Settings())
    monkeypatch.setattr(cli.Redis, "from_url", lambda *_args, **_kwargs: RedisClient())
    monkeypatch.setattr(cli, "ArtifactStorageService", lambda _settings: Storage())
    if container:
        monkeypatch.setattr(cli.shutil, "which", lambda executable: "C:/tools/docker.exe")

    async def restore(settings, manifest, **kwargs):
        captured.update({
            "postgres": settings.database.postgres_database,
            "mysql": settings.database.mysql_database,
            "manifest": manifest,
            **kwargs,
        })
        return {"manifest_id": "test", "stages": {}}

    monkeypatch.setattr(cli, "restore_backup_manifest", restore)
    destination_map = tmp_path / "runner-destinations.json"
    destination_map.write_text("{}", encoding="utf-8")
    local_destination_map = tmp_path / "local-destinations.json"
    local_destination_map.write_text("{}", encoding="utf-8")
    result = await cli.execute(SimpleNamespace(
        manifest=tmp_path / "manifest.json",
        postgres_database="target-pg",
        mysql_database="target-mysql",
        mysql_client_options="private.cnf",
        redis_database=2,
        postgres_docker_container=container,
        postgres_docker_port=port,
        mysql_docker_container=container,
        timeout=7,
        runner_destination_root=tmp_path / "runner-target",
        runner_artifact_destinations=destination_map,
        local_file_destination_root=tmp_path / "local-target",
        local_artifact_destinations=local_destination_map,
        require_retention_complete=True,
    ))

    assert result["manifest_id"] == "test"
    assert captured["postgres"] == "target-pg"
    assert captured["mysql"] == "target-mysql"
    assert captured["redis_client"].connection_pool.connection_kwargs["db"] == 2
    assert captured["mysql_client_options"] == "private.cnf"
    assert captured["timeout"] == 7
    assert captured["runner_destination_root"] == tmp_path / "runner-target"
    assert captured["runner_artifact_destinations"] == {}
    assert captured["local_file_destination_root"] == tmp_path / "local-target"
    assert captured["local_artifact_destinations"] == {}
    assert captured["require_retention_complete"] is True
    if container:
        assert captured["postgres_restore_command"] == (
            "C:/tools/docker.exe", "exec", "--interactive", "--env", f"PGPORT={port}", *(part for key in (
                "PGHOST", "PGUSER", "PGPASSWORD", "PGDATABASE", "PGCONNECT_TIMEOUT")
                for part in ("--env", key)), container, "pg_restore")
        assert captured["mysql_restore_command"] == (
            "C:/tools/docker.exe", "exec", "--interactive", container, "mysql")
    else:
        assert captured["postgres_restore_command"] == ("pg_restore",)
        assert captured["mysql_restore_command"] == ("mysql",)
