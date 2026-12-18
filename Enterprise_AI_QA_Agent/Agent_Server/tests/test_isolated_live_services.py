import json
from types import SimpleNamespace

import pytest

import tests.isolated_live_services as isolated_services
from tests.isolated_live_services import (
    assert_isolated_settings,
    assert_pgvector_extension_version,
    assert_postgres_data_volume,
    assert_redisearch_available,
    assert_service_port_binding,
    assert_vector_redis_container_is_ephemeral,
    configure_isolated_environment,
    verify_isolated_containers,
)


def test_isolated_environment_overrides_live_service_targets_without_changing_credentials():
    environment = {"DATABASE__POSTGRES_PASSWORD": "keep-configured-password"}

    configure_isolated_environment(environment)

    assert environment["DATABASE__POSTGRES_HOST"] == "127.0.0.1"
    assert environment["DATABASE__POSTGRES_PORT"] == "55439"
    assert environment["DATABASE__POSTGRES_USER"] == "postgres"
    assert environment["DATABASE__POSTGRES_DATABASE"] == "qa_agent_test"
    assert environment["DATABASE__REDIS_URL"] == "redis://127.0.0.1:56379/15"
    assert environment["QA_ISOLATED_RUNTIME_REDIS_URL"] == "redis://127.0.0.1:56379/15"
    assert environment["DATABASE__POSTGRES_PASSWORD"] == "keep-configured-password"
    assert environment["RUN_LIVE_POSTGRES_TESTS"] == "1"
    assert environment["RUN_LIVE_REDIS_TESTS"] == "1"


@pytest.mark.parametrize("database", ["11", "12", "13", "14"])
def test_isolated_environment_can_select_a_reserved_secondary_redis_database(database):
    environment = {"QA_ISOLATED_REDIS_DATABASE": database}

    configure_isolated_environment(environment)

    expected = f"redis://127.0.0.1:56379/{database}"
    assert environment["DATABASE__REDIS_URL"] == expected
    assert environment["QA_ISOLATED_RUNTIME_REDIS_URL"] == expected
    settings = SimpleNamespace(database=SimpleNamespace(
        postgres_host="127.0.0.1",
        postgres_port=55439,
        postgres_user="postgres",
        postgres_database="qa_agent_test",
        redis_url=expected,
    ))
    assert_isolated_settings(settings, redis_target=("127.0.0.1", 56379, int(database)))


def test_isolated_environment_can_select_an_explicit_loopback_redis_container():
    environment = {
        "QA_ISOLATED_REDIS_CONTAINER": "aiqa-v4-redis-test-fresh",
        "QA_ISOLATED_REDIS_HOST_PORT": "56380",
        "QA_ISOLATED_REDIS_DATABASE": "11",
    }

    configure_isolated_environment(environment)

    expected = "redis://127.0.0.1:56380/11"
    assert environment["DATABASE__REDIS_URL"] == expected
    assert environment["QA_ISOLATED_RUNTIME_REDIS_URL"] == expected
    settings = SimpleNamespace(database=SimpleNamespace(
        postgres_host="127.0.0.1",
        postgres_port=55439,
        postgres_user="postgres",
        postgres_database="qa_agent_test",
        redis_url=expected,
    ))
    assert_isolated_settings(settings, redis_target=("127.0.0.1", 56380, 11))


def test_isolated_environment_can_select_db0_only_for_an_explicit_vector_container():
    environment = {
        "QA_ISOLATED_REDIS_CONTAINER": "aiqa-v4-redis-test-vector-live",
        "QA_ISOLATED_REDIS_HOST_PORT": "56381",
        "QA_ISOLATED_REDIS_DATABASE": "0",
    }

    configure_isolated_environment(environment)

    expected = "redis://127.0.0.1:56381/0"
    assert environment["DATABASE__REDIS_URL"] == expected
    assert environment["QA_ISOLATED_RUNTIME_REDIS_URL"] == expected
    settings = SimpleNamespace(database=SimpleNamespace(
        postgres_host="127.0.0.1",
        postgres_port=55439,
        postgres_user="postgres",
        postgres_database="qa_agent_test",
        redis_url=expected,
    ))
    assert_isolated_settings(settings, redis_target=("127.0.0.1", 56381, 0))


def test_isolated_environment_can_explicitly_select_the_existing_bigdata_redis_db0():
    environment = {
        "QA_USE_EXISTING_REDIS": "1",
        "QA_ISOLATED_REDIS_DATABASE": "0",
        "QA_ISOLATED_REDIS_HOST_PORT": "6379",
    }

    configure_isolated_environment(environment)

    expected = "redis://127.0.0.1:6379/0"
    assert environment["DATABASE__REDIS_URL"] == expected
    assert environment["QA_ISOLATED_RUNTIME_REDIS_URL"] == expected
    settings = SimpleNamespace(database=SimpleNamespace(
        postgres_host="127.0.0.1",
        postgres_port=55439,
        postgres_user="postgres",
        postgres_database="qa_agent_test",
        redis_url=expected,
    ))
    assert_isolated_settings(settings, redis_target=("127.0.0.1", 6379, 0))


def test_existing_bigdata_redis_requires_db0_and_the_default_port():
    with pytest.raises(ValueError, match="requires QA_ISOLATED_REDIS_DATABASE=0"):
        configure_isolated_environment({
            "QA_USE_EXISTING_REDIS": "1",
            "QA_ISOLATED_REDIS_DATABASE": "15",
            "QA_ISOLATED_REDIS_HOST_PORT": "6379",
        })


def test_existing_bigdata_redis_can_explicitly_select_an_empty_secondary_database():
    environment = {
        "QA_USE_EXISTING_REDIS": "1",
        "QA_USE_EXISTING_REDIS_EMPTY_DB": "1",
        "QA_ISOLATED_REDIS_DATABASE": "1",
        "QA_ISOLATED_REDIS_HOST_PORT": "6379",
    }

    configure_isolated_environment(environment)

    expected = "redis://127.0.0.1:6379/1"
    assert environment["DATABASE__REDIS_URL"] == expected
    assert environment["QA_ISOLATED_RUNTIME_REDIS_URL"] == expected
    settings = SimpleNamespace(database=SimpleNamespace(
        postgres_host="127.0.0.1",
        postgres_port=55439,
        postgres_user="postgres",
        postgres_database="qa_agent_test",
        redis_url=expected,
    ))
    assert_isolated_settings(settings, redis_target=("127.0.0.1", 6379, 1))


def test_existing_bigdata_redis_rejects_secondary_database_without_empty_marker():
    with pytest.raises(ValueError, match="QA_USE_EXISTING_REDIS_EMPTY_DB=1"):
        configure_isolated_environment({
            "QA_USE_EXISTING_REDIS": "1",
            "QA_ISOLATED_REDIS_DATABASE": "1",
            "QA_ISOLATED_REDIS_HOST_PORT": "6379",
        })

    with pytest.raises(ValueError, match="requires QA_ISOLATED_REDIS_HOST_PORT=6379"):
        configure_isolated_environment({
            "QA_USE_EXISTING_REDIS": "1",
            "QA_ISOLATED_REDIS_DATABASE": "0",
            "QA_ISOLATED_REDIS_HOST_PORT": "56379",
        })


def test_isolated_environment_rejects_db0_without_dedicated_vector_container():
    environment = {
        "QA_ISOLATED_REDIS_CONTAINER": "aiqa-v4-redis-test",
        "QA_ISOLATED_REDIS_HOST_PORT": "56379",
        "QA_ISOLATED_REDIS_DATABASE": "0",
    }

    with pytest.raises(ValueError, match="requires an explicitly selected vector test container"):
        configure_isolated_environment(environment)


def test_isolated_environment_rejects_redis_databases_outside_the_test_allowlist():
    environment = {"QA_ISOLATED_REDIS_DATABASE": "9"}

    with pytest.raises(ValueError, match="QA_ISOLATED_REDIS_DATABASE must be one of 11, 12, 13, 14, 15"):
        configure_isolated_environment(environment)


def test_dedicated_vector_redis_has_no_persistent_mounts():
    assert_vector_redis_container_is_ephemeral([])
    assert_vector_redis_container_is_ephemeral(None)

    with pytest.raises(ValueError, match="must not have persistent mounts"):
        assert_vector_redis_container_is_ephemeral([{
            "Type": "volume",
            "Name": "qa-vector-redis-data",
            "Destination": "/data",
        }])


def test_dedicated_vector_redis_preflight_requires_redisearch():
    class RedisSearchClient:
        def execute_command(self, *args):
            assert args == ("FT._LIST",)
            return []

    class PlainRedisClient:
        def execute_command(self, *args):
            raise RuntimeError("unknown command 'FT._LIST'")

    assert_redisearch_available(RedisSearchClient())
    with pytest.raises(RuntimeError, match=r"requires RediSearch \(FT\._LIST\)"):
        assert_redisearch_available(PlainRedisClient())


def test_isolated_settings_reports_selected_redis_target_when_database_path_is_invalid():
    settings = SimpleNamespace(database=SimpleNamespace(
        postgres_host="127.0.0.1",
        postgres_port=55439,
        postgres_user="postgres",
        postgres_database="qa_agent_test",
        redis_url="redis://127.0.0.1:56379/not-a-database",
    ))

    with pytest.raises(ValueError, match="isolated Redis target 127.0.0.1:56379/12"):
        assert_isolated_settings(settings, redis_target=("127.0.0.1", 56379, 12))


def test_isolated_settings_accept_only_the_chat_owned_postgres_and_redis_targets():
    settings = SimpleNamespace(database=SimpleNamespace(
        postgres_host="127.0.0.1",
        postgres_port=55439,
        postgres_user="postgres",
        postgres_database="qa_agent_test",
        redis_url="redis://127.0.0.1:56379/15",
    ))

    assert_isolated_settings(settings)

    settings.database.postgres_port = 5432
    with pytest.raises(ValueError, match="isolated PostgreSQL target"):
        assert_isolated_settings(settings)

    settings.database.postgres_port = 55439
    settings.database.postgres_database = "QA-Agent"
    with pytest.raises(ValueError, match="isolated PostgreSQL target"):
        assert_isolated_settings(settings)

    settings.database.postgres_database = "qa_agent_test"
    settings.database.postgres_user = "shared_development_role"
    with pytest.raises(ValueError, match="isolated PostgreSQL test role"):
        assert_isolated_settings(settings)

    settings.database.postgres_user = "postgres"
    settings.database.redis_url = "redis://127.0.0.1:6379/0"
    with pytest.raises(ValueError, match="isolated Redis target"):
        assert_isolated_settings(settings)


@pytest.mark.parametrize(
    ("container_port", "expected_host_port", "ports"),
    [
        (5432, 55439, {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "55439"}]}),
        (6379, 56379, {"6379/tcp": [{"HostIp": "127.0.0.1", "HostPort": "56379"}]}),
    ],
)
def test_container_port_binding_requires_exact_loopback_mapping(container_port, expected_host_port, ports):
    assert_service_port_binding("test-container", ports, container_port, expected_host_port)


def test_container_port_binding_rejects_shared_or_non_loopback_endpoints():
    with pytest.raises(ValueError, match="loopback port binding"):
        assert_service_port_binding("test-container", {
            "5432/tcp": [{"HostIp": "0.0.0.0", "HostPort": "55439"}],
        }, 5432, 55439)

    with pytest.raises(ValueError, match="loopback port binding"):
        assert_service_port_binding("test-container", {
            "5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "5432"}],
        }, 5432, 55439)


def test_postgres_container_must_use_its_independent_data_volume():
    assert_postgres_data_volume([{
        "Type": "volume",
        "Name": "aiqa-v4-pg19-test-data",
        "Destination": "/var/lib/postgresql",
    }])

    with pytest.raises(ValueError, match="independent .* data volume"):
        assert_postgres_data_volume([{
            "Type": "volume",
            "Name": "bigdata-major-data",
            "Destination": "/var/lib/postgresql",
        }])


def test_postgres_preflight_requires_the_fixed_pgvector_version():
    assert_pgvector_extension_version("0.8.6", None)
    assert_pgvector_extension_version("0.8.6", "0.8.6")

    with pytest.raises(ValueError, match="available pgvector version must be 0.8.6"):
        assert_pgvector_extension_version("0.8.7", None)

    with pytest.raises(ValueError, match="available pgvector version must be 0.8.6"):
        assert_pgvector_extension_version(None, None)

    with pytest.raises(ValueError, match="installed pgvector version must be 0.8.6"):
        assert_pgvector_extension_version("0.8.6", "0.8.7")


def test_isolated_container_preflight_checks_the_selected_redis_loopback_binding(monkeypatch):
    inspected = []
    postgres_ports = {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "55439"}]}
    postgres_mounts = [{"Type": "volume", "Name": "aiqa-v4-pg19-test-data",
        "Destination": "/var/lib/postgresql"}]
    redis_ports = {"6379/tcp": [{"HostIp": "127.0.0.1", "HostPort": "56380"}]}

    def inspect(container_name, format_string):
        inspected.append((container_name, format_string))
        if format_string == "{{.State.Status}}":
            return "running"
        if container_name == "aiqa-v4-pg19-test" and format_string == "{{json .NetworkSettings.Ports}}":
            return json.dumps(postgres_ports)
        if container_name == "aiqa-v4-pg19-test":
            return json.dumps(postgres_mounts)
        return json.dumps(redis_ports)

    monkeypatch.setattr(isolated_services, "_docker_inspect", inspect)
    verify_isolated_containers({
        "QA_ISOLATED_REDIS_CONTAINER": "aiqa-v4-redis-test-fresh",
        "QA_ISOLATED_REDIS_HOST_PORT": "56380",
        "QA_ISOLATED_REDIS_DATABASE": "11",
    })

    assert any(name == "aiqa-v4-redis-test-fresh" for name, _ in inspected)


def test_existing_bigdata_redis_preflight_does_not_inspect_or_restart_a_redis_container(monkeypatch):
    inspected = []
    postgres_ports = {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": "55439"}]}
    postgres_mounts = [{"Type": "volume", "Name": "aiqa-v4-pg19-test-data",
        "Destination": "/var/lib/postgresql"}]

    def inspect(container_name, format_string):
        inspected.append((container_name, format_string))
        if format_string == "{{.State.Status}}":
            return "running"
        if format_string == "{{json .NetworkSettings.Ports}}":
            return json.dumps(postgres_ports)
        return json.dumps(postgres_mounts)

    monkeypatch.setattr(isolated_services, "_docker_inspect", inspect)
    verify_isolated_containers({
        "QA_USE_EXISTING_REDIS": "1",
        "QA_ISOLATED_REDIS_DATABASE": "0",
        "QA_ISOLATED_REDIS_HOST_PORT": "6379",
    })

    assert all(name == "aiqa-v4-pg19-test" for name, _ in inspected)
