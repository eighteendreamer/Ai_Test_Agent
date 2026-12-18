"""Run framework integration tests only against this workspace's isolated services."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
from typing import MutableMapping
from urllib.parse import urlsplit


AGENT_SERVER_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT_SERVER_ROOT))
POSTGRES_CONTAINER = "aiqa-v4-pg19-test"
POSTGRES_VOLUME = "aiqa-v4-pg19-test-data"
REDIS_CONTAINER = "aiqa-v4-redis-test"
POSTGRES_TARGET = ("127.0.0.1", 55439, "qa_agent_test")
REDIS_TARGET = ("127.0.0.1", 56379, 15)
REDIS_DATABASE_ENV = "QA_ISOLATED_REDIS_DATABASE"
REDIS_CONTAINER_ENV = "QA_ISOLATED_REDIS_CONTAINER"
REDIS_HOST_PORT_ENV = "QA_ISOLATED_REDIS_HOST_PORT"
USE_EXISTING_REDIS_ENV = "QA_USE_EXISTING_REDIS"
USE_EXISTING_REDIS_EMPTY_DB_ENV = "QA_USE_EXISTING_REDIS_EMPTY_DB"
ALLOWED_REDIS_DATABASES = frozenset({11, 12, 13, 14, 15})
ALLOWED_EXISTING_EMPTY_REDIS_DATABASES = frozenset({1, 3, 8, 9})
REDIS_VECTOR_CONTAINER_PREFIX = "aiqa-v4-redis-test-vector-"
EXISTING_REDIS_TARGET = ("127.0.0.1", 6379, 0)
PGVECTOR_VERSION = "0.8.6"


def _isolated_redis_target(environment: MutableMapping[str, str]) -> tuple[str, int, int]:
    raw_database = str(environment.get(REDIS_DATABASE_ENV, REDIS_TARGET[2])).strip()
    use_existing = str(environment.get(USE_EXISTING_REDIS_ENV, "")).strip() == "1"
    if use_existing:
        raw_port = str(environment.get(REDIS_HOST_PORT_ENV, "6379")).strip()
        if raw_port != "6379":
            raise ValueError(
                f"{USE_EXISTING_REDIS_ENV}=1 requires {REDIS_HOST_PORT_ENV}=6379"
            )
        if raw_database != "0":
            if str(environment.get(USE_EXISTING_REDIS_EMPTY_DB_ENV, "")).strip() != "1":
                raise ValueError(
                    f"{USE_EXISTING_REDIS_ENV}=1 requires {REDIS_DATABASE_ENV}=0, or "
                    f"{USE_EXISTING_REDIS_EMPTY_DB_ENV}=1 for an explicitly selected empty database"
                )
            if raw_database not in {str(database) for database in ALLOWED_EXISTING_EMPTY_REDIS_DATABASES}:
                allowed = ", ".join(
                    str(database) for database in sorted(ALLOWED_EXISTING_EMPTY_REDIS_DATABASES)
                )
                raise ValueError(f"{REDIS_DATABASE_ENV} must be one of {allowed}")
            return EXISTING_REDIS_TARGET[0], int(raw_port), int(raw_database)
        return EXISTING_REDIS_TARGET
    if raw_database == "0":
        container = str(environment.get(REDIS_CONTAINER_ENV, "")).strip()
        raw_port = str(environment.get(REDIS_HOST_PORT_ENV, "")).strip()
        if not container.startswith(REDIS_VECTOR_CONTAINER_PREFIX) or not raw_port:
            raise ValueError(
                f"{REDIS_DATABASE_ENV}=0 requires an explicitly selected vector test container "
                f"({REDIS_VECTOR_CONTAINER_PREFIX}*) and host port"
            )
    elif raw_database not in {str(database) for database in ALLOWED_REDIS_DATABASES}:
        allowed = ", ".join(str(database) for database in sorted(ALLOWED_REDIS_DATABASES))
        raise ValueError(f"{REDIS_DATABASE_ENV} must be one of {allowed}")
    raw_port = str(environment.get(REDIS_HOST_PORT_ENV, REDIS_TARGET[1])).strip()
    try:
        port = int(raw_port)
    except ValueError as exc:
        raise ValueError(f"{REDIS_HOST_PORT_ENV} must be a valid TCP port") from exc
    if not 1 <= port <= 65535:
        raise ValueError(f"{REDIS_HOST_PORT_ENV} must be between 1 and 65535")
    return REDIS_TARGET[0], port, int(raw_database)


def _isolated_redis_container(environment: MutableMapping[str, str]) -> str:
    container = str(environment.get(REDIS_CONTAINER_ENV, REDIS_CONTAINER)).strip()
    if not container.startswith("aiqa-v4-redis-test"):
        raise ValueError(
            f"{REDIS_CONTAINER_ENV} must identify an aiqa-v4-redis-test container"
        )
    return container


def configure_isolated_environment(environment: MutableMapping[str, str]) -> None:
    """Override connection destinations while preserving configured credentials."""
    host, port, database = POSTGRES_TARGET
    redis_host, redis_port, redis_database = _isolated_redis_target(environment)
    redis_url = f"redis://{redis_host}:{redis_port}/{redis_database}"
    environment.update({
        "DATABASE__POSTGRES_HOST": host,
        "DATABASE__POSTGRES_PORT": str(port),
        "DATABASE__POSTGRES_USER": "postgres",
        "DATABASE__POSTGRES_DATABASE": database,
        "DATABASE__REDIS_URL": redis_url,
        "QA_ISOLATED_RUNTIME_REDIS_URL": redis_url,
        "RUN_LIVE_POSTGRES_TESTS": "1",
        "RUN_LIVE_REDIS_TESTS": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
    })


def assert_isolated_settings(settings, *, redis_target=REDIS_TARGET) -> None:
    """Fail before tests connect if settings resolve to any other endpoint."""
    database = settings.database
    expected_host, expected_port, expected_database = POSTGRES_TARGET
    if (database.postgres_host, database.postgres_port, database.postgres_database) != (
        expected_host,
        expected_port,
        expected_database,
    ):
        raise ValueError(
            "Live framework tests require isolated PostgreSQL target "
            f"{expected_host}:{expected_port}/{expected_database}; received "
            f"{database.postgres_host}:{database.postgres_port}/{database.postgres_database}"
        )
    if database.postgres_user != "postgres":
        raise ValueError("Live framework tests require the isolated PostgreSQL test role")

    redis_url = urlsplit(database.redis_url)
    redis_host, redis_port, redis_database = redis_target
    try:
        selected_redis_database = int(redis_url.path.lstrip("/"))
    except ValueError as exc:
        raise ValueError(
            "Live framework tests require isolated Redis target "
            f"{redis_host}:{redis_port}/{redis_database}; "
            f"received invalid database path {redis_url.path!r}"
        ) from exc
    if (redis_url.scheme, redis_url.hostname, redis_url.port, selected_redis_database) != (
        "redis",
        redis_host,
        redis_port,
        redis_database,
    ):
        raise ValueError(
            "Live framework tests require isolated Redis target "
            f"{redis_host}:{redis_port}/{redis_database}; received "
            f"{redis_url.hostname}:{redis_url.port}/{redis_url.path.lstrip('/')}"
        )


def assert_service_port_binding(
    container_name: str,
    ports: dict,
    container_port: int,
    expected_host_port: int,
) -> None:
    bindings = ports.get(f"{container_port}/tcp") or []
    if len(bindings) != 1:
        raise ValueError(
            f"{container_name} must have one loopback port binding for {container_port}/tcp"
        )
    binding = bindings[0]
    if (binding.get("HostIp"), binding.get("HostPort")) != (
        "127.0.0.1",
        str(expected_host_port),
    ):
        raise ValueError(
            f"{container_name} loopback port binding must expose {container_port}/tcp only on "
            f"127.0.0.1:{expected_host_port}"
        )


def assert_postgres_data_volume(mounts: list[dict]) -> None:
    matching = [
        mount
        for mount in mounts
        if mount.get("Destination") == "/var/lib/postgresql"
    ]
    if (
        len(matching) != 1
        or matching[0].get("Type") != "volume"
        or matching[0].get("Name") != POSTGRES_VOLUME
    ):
        raise ValueError(
            "PostgreSQL test container must use the independent "
            f"{POSTGRES_VOLUME} data volume"
        )


def assert_pgvector_extension_version(
    available_version: str | None,
    installed_version: str | None,
) -> None:
    """Require the isolated server's fixed extension and any existing install."""
    if available_version != PGVECTOR_VERSION:
        raise ValueError(
            "Isolated PostgreSQL available pgvector version must be "
            f"{PGVECTOR_VERSION}; received {available_version!r}"
        )
    if installed_version is not None and installed_version != PGVECTOR_VERSION:
        raise ValueError(
            "Isolated PostgreSQL installed pgvector version must be "
            f"{PGVECTOR_VERSION}; received {installed_version!r}"
        )


def assert_vector_redis_container_is_ephemeral(mounts: list[dict] | None) -> None:
    if mounts:
        raise ValueError("Dedicated Redis vector test container must not have persistent mounts")


def assert_redisearch_available(client) -> None:
    try:
        client.execute_command("FT._LIST")
    except Exception as exc:
        raise RuntimeError(
            "Dedicated Redis vector test container requires RediSearch (FT._LIST); "
            f"received {type(exc).__name__}"
        ) from None


def _docker_inspect(container_name: str, format_string: str) -> str:
    result = subprocess.run(
        ["docker", "inspect", "--format", format_string, container_name],
        check=False,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "no stderr"
        raise RuntimeError(
            f"Cannot inspect required test container {container_name} "
            f"(exit {result.returncode}): {detail}"
        )
    return result.stdout.strip()


def verify_isolated_containers(environment: MutableMapping[str, str] | None = None) -> None:
    environment = environment if environment is not None else os.environ
    redis_target = _isolated_redis_target(environment)
    use_existing = str(environment.get(USE_EXISTING_REDIS_ENV, "")).strip() == "1"
    redis_container = None if use_existing else _isolated_redis_container(environment)
    for container_name in (POSTGRES_CONTAINER, *(() if redis_container is None else (redis_container,))):
        if _docker_inspect(container_name, "{{.State.Status}}") != "running":
            raise RuntimeError(f"Required isolated test container is not running: {container_name}")

    postgres_ports = json.loads(
        _docker_inspect(POSTGRES_CONTAINER, "{{json .NetworkSettings.Ports}}")
    )
    postgres_mounts = json.loads(_docker_inspect(POSTGRES_CONTAINER, "{{json .Mounts}}"))
    assert_service_port_binding(POSTGRES_CONTAINER, postgres_ports, 5432, POSTGRES_TARGET[1])
    assert_postgres_data_volume(postgres_mounts)
    if redis_container is not None:
        redis_ports = json.loads(_docker_inspect(redis_container, "{{json .NetworkSettings.Ports}}"))
        assert_service_port_binding(redis_container, redis_ports, 6379, redis_target[1])
    if redis_target[2] == 0 and redis_container is not None:
        redis_mounts = json.loads(_docker_inspect(redis_container, "{{json .Mounts}}"))
        assert_vector_redis_container_is_ephemeral(redis_mounts)


def verify_isolated_services() -> tuple[str, str]:
    """Read-only preflight for the exact configured database and Redis instance."""
    from src.core.config import get_settings

    settings = get_settings()
    redis_target = _isolated_redis_target(os.environ)
    assert_isolated_settings(settings, redis_target=redis_target)

    import psycopg
    import redis

    host, port, database_name = POSTGRES_TARGET
    try:
        with psycopg.connect(
            host=host,
            port=port,
            dbname=database_name,
            user=settings.database.postgres_user,
            password=settings.database.postgres_password,
            connect_timeout=5,
        ) as connection, connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), current_setting('server_version_num'), "
                "current_setting('server_version'), "
                "(SELECT default_version FROM pg_available_extensions WHERE name = 'vector'), "
                "(SELECT extversion FROM pg_extension WHERE extname = 'vector')")
            (actual_database, version_number, version_text,
                vector_available_version, vector_installed_version) = cursor.fetchone()
    except Exception as exc:
        raise RuntimeError(
            f"Isolated PostgreSQL preflight failed at {host}:{port}/{database_name} "
            f"({type(exc).__name__})"
        ) from None
    if actual_database != database_name or int(version_number) // 10000 != 19:
        raise RuntimeError(
            "PostgreSQL preflight identity mismatch: expected PostgreSQL 19.0 "
            f"database {database_name}"
        )
    try:
        assert_pgvector_extension_version(vector_available_version, vector_installed_version)
    except ValueError as exc:
        raise RuntimeError(f"PostgreSQL preflight extension mismatch: {exc}") from exc

    redis_host, redis_port, redis_database = redis_target
    client = redis.Redis.from_url(
        settings.database.redis_url,
        decode_responses=True,
        socket_connect_timeout=3,
        socket_timeout=3,
    )
    try:
        if not client.ping():
            raise RuntimeError("Redis test instance did not answer PING")
        redis_version = str(client.info("server").get("redis_version") or "unknown")
        if redis_database == 0:
            assert_redisearch_available(client)
    except Exception as exc:
        raise RuntimeError(
            f"Isolated Redis preflight failed at {redis_host}:{redis_port}/{redis_database} "
            f"({type(exc).__name__})"
        ) from None
    finally:
        client.close()

    vector_state = "installed" if vector_installed_version else "available"
    return f"{version_text} {database_name} (pgvector {PGVECTOR_VERSION} {vector_state})", redis_version


def run_pytest(arguments: list[str]) -> int:
    if not arguments:
        raise ValueError("Pass one or more pytest files or node IDs to the isolated test runner")

    configure_isolated_environment(os.environ)
    verify_isolated_containers(os.environ)
    postgres_identity, redis_version = verify_isolated_services()
    redis_host, redis_port, redis_database = _isolated_redis_target(os.environ)
    print(
        "Verified isolated services: PostgreSQL "
        f"{postgres_identity} at 127.0.0.1:55439; Redis {redis_version} at "
        f"{redis_host}:{redis_port}/{redis_database}",
        flush=True,
    )
    result = subprocess.run(
        [sys.executable, "-u", "-m", "pytest", *arguments],
        check=False,
        cwd=AGENT_SERVER_ROOT,
        env=os.environ.copy(),
    )
    return result.returncode


def main() -> int:
    import argparse

    parser = argparse.ArgumentParser(
        description="Run pytest after verifying the isolated PG19 and Redis test containers."
    )
    parser.add_argument("pytest_args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    pytest_args = list(args.pytest_args)
    if pytest_args and pytest_args[0] == "--":
        pytest_args.pop(0)
    try:
        return run_pytest(pytest_args)
    except (RuntimeError, ValueError) as exc:
        parser.exit(2, f"isolated pytest preflight failed: {exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
