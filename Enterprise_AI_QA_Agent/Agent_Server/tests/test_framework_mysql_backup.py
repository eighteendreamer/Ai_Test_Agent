"""Native MySQL archives of declared InnoDB tables in owned test databases."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from src.core.config import get_settings
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.sqlalchemy_runtime import mysql_engine, mysql_raw_connection
from src.schemas.settings import ModelConfigUpdateRequest


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_MYSQL_BACKUP_TESTS") != "1",
    reason="requires an authorized MySQL and preinstalled native clients; starts no service")


@pytest.fixture
def mysql_pair(tmp_path):
    base = get_settings().model_copy(deep=True)
    names = ["up_h12_mysql_" + uuid4().hex[:16] for _ in range(2)]
    created = []
    try:
        with mysql_raw_connection(base) as conn, conn.cursor() as cur:
            for name in names:
                assert re.fullmatch(r"up_h12_mysql_[0-9a-f]{16}", name)
                cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s", (name,))
                assert cur.fetchone() is None
                cur.execute(f"CREATE DATABASE `{name}` CHARACTER SET utf8mb4")
                created.append(name)
        source, target = (base.model_copy(deep=True) for _ in names)
        source.database.mysql_database, target.database.mysql_database = names
        source.database.llm_model_table = target.database.llm_model_table = "original_models"
        yield source, target
    finally:
        for selected in (locals().get("source"), locals().get("target")):
            if selected is not None:
                mysql_engine(selected).dispose()
        with mysql_raw_connection(base) as conn, conn.cursor() as cur:
            for name in reversed(created):
                # Only the two successfully created UUID databases are removable.
                cur.execute("SELECT COUNT(*) AS total FROM information_schema.PROCESSLIST WHERE DB=%s", (name,))
                assert cur.fetchone()["total"] == 0
                cur.execute(f"DROP DATABASE `{name}`")


@pytest.fixture
def mysql_tools(tmp_path):
    """Credentials travel on stdin into a mode-600, test-owned option file."""
    settings = get_settings()
    password = settings.database.mysql_password
    escaped = password.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r")
    content = ('[client]\npassword="' + escaped + '"\n').encode()
    container = os.getenv("FRAMEWORK_BACKUP_MYSQL_CONTAINER", "").strip()
    if container:
        docker = shutil.which("docker")
        assert docker
        name = "/tmp/qa-h12-mysql-" + uuid4().hex + ".cnf"
        result = subprocess.run([docker, "exec", "--interactive", container, "sh", "-c",
            'umask 077; set -C; cat > "$1"', "sh", name], input=content, capture_output=True, timeout=30)
        assert result.returncode == 0, (result.stdout, result.stderr)
        try:
            yield (docker, "exec", "--interactive", container, "mysqldump"), (
                docker, "exec", "--interactive", container, "mysql"), name
        finally:
            result = subprocess.run([docker, "exec", container, "rm", "--", name], capture_output=True, timeout=30)
            assert result.returncode == 0, (result.stdout, result.stderr)
    else:
        dump, restore = shutil.which("mysqldump"), shutil.which("mysql")
        assert dump and restore, "Select native clients or an explicitly existing container"
        path = tmp_path / "private-client.cnf"
        path.write_bytes(content)
        try:
            yield (dump,), (restore,), str(path)
        finally:
            path.unlink()


def rows(settings, table):
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT * FROM `{table}` ORDER BY id")
        return cur.fetchall()


def populate(settings):
    models = MySQLModelConfigStore(settings)
    models.initialize()
    models.upsert(ModelConfigUpdateRequest(model_name="原模型", provider="openai",
        base_url="http://127.0.0.1:1/v1", api_key=uuid4().hex, is_active=True,
        use_provider_defaults=False, max_output_tokens=1024))
    with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE original_values (id BIGINT AUTO_INCREMENT PRIMARY KEY, raw_value BLOB, "
            "payload JSON, nullable_value TEXT, zero_value INT) ENGINE=InnoDB AUTO_INCREMENT=37")
        cur.execute("INSERT INTO original_values(raw_value,payload,nullable_value,zero_value) VALUES (%s,%s,%s,%s)",
            (b"\x00\r\n\xff", json.dumps({"原文": False, "value": 0}), None, 0))
    return ["original_models", "original_values"]


def test_native_declared_tables_restore_original_model_and_binary_sequence(mysql_pair, mysql_tools, tmp_path):
    from src.runtime.framework_mysql_backup import backup_mysql_tables, restore_mysql_tables

    source, target = mysql_pair
    dump, restore, options = mysql_tools
    tables = populate(source)
    originals = {table: rows(source, table) for table in tables}
    original_model = MySQLModelConfigStore(source).get_default_active()
    archive = tmp_path / "private-mysql.sql"
    reference = backup_mysql_tables(source, tables, archive, client_options=options, dump_command=dump)
    assert reference.command_output.stdout == reference.command_output.stderr == b""
    assert reference.tables == tuple(tables)
    assert reference.archive_sha256 == hashlib.sha256(archive.read_bytes()).hexdigest()
    observed = restore_mysql_tables(target, archive, reference, client_options=options, restore_command=restore)
    assert observed.stdout == observed.stderr == b""
    assert {table: rows(target, table) for table in tables} == originals
    assert {table: rows(source, table) for table in tables} == originals
    assert MySQLModelConfigStore(target).get_default_active() == original_model
    with mysql_raw_connection(target) as conn, conn.cursor() as cur:
        cur.execute("INSERT INTO original_values(zero_value) VALUES (0)")
        cur.execute("SELECT LAST_INSERT_ID() AS id")
        assert cur.fetchone()["id"] == 38
    assert rows(source, "original_values") == originals["original_values"]


@pytest.mark.parametrize("rejection", ["digest", "occupied_table", "occupied_routine"])
def test_corrupt_or_nonempty_target_is_rejected_without_changes(mysql_pair, mysql_tools, tmp_path, rejection):
    from src.runtime.framework_mysql_backup import backup_mysql_tables, restore_mysql_tables

    source, target = mysql_pair
    dump, restore, options = mysql_tools
    tables = populate(source)
    original = {table: rows(source, table) for table in tables}
    archive = tmp_path / "protected.sql"
    reference = backup_mysql_tables(source, tables, archive, client_options=options, dump_command=dump)
    with mysql_raw_connection(target) as conn, conn.cursor() as cur:
        if rejection == "occupied_table":
            cur.execute("CREATE TABLE occupied(id INT PRIMARY KEY) ENGINE=InnoDB")
            cur.execute("INSERT INTO occupied VALUES (42)")
        elif rejection == "occupied_routine":
            cur.execute("CREATE FUNCTION occupied() RETURNS INTEGER DETERMINISTIC RETURN 42")
    if rejection == "digest":
        archive.write_bytes(archive.read_bytes() + b"corrupt")
    with pytest.raises(ValueError, match="differs|empty"):
        restore_mysql_tables(target, archive, reference, client_options=options, restore_command=restore)
    assert {table: rows(source, table) for table in tables} == original
    with mysql_raw_connection(target) as conn, conn.cursor() as cur:
        cur.execute("SHOW TABLES")
        assert len(cur.fetchall()) == (1 if rejection == "occupied_table" else 0)
        if rejection == "occupied_table":
            cur.execute("SELECT id FROM occupied")
            assert cur.fetchone()["id"] == 42
        if rejection == "occupied_routine":
            cur.execute("SELECT occupied() AS id")
            assert cur.fetchone()["id"] == 42


def test_nontransactional_or_missing_declaration_never_publishes(mysql_pair, mysql_tools, tmp_path):
    from src.runtime.framework_mysql_backup import backup_mysql_tables

    source, _ = mysql_pair
    dump, _, options = mysql_tools
    with mysql_raw_connection(source) as conn, conn.cursor() as cur:
        cur.execute("CREATE TABLE original_nontransactional(id INT) ENGINE=MyISAM")
    for tables in (["original_nontransactional"], ["missing"], []):
        archive = tmp_path / (uuid4().hex + ".sql")
        with pytest.raises(ValueError, match="InnoDB|declared"):
            backup_mysql_tables(source, tables, archive, client_options=options, dump_command=dump)
        assert not archive.exists()


def test_native_restore_error_retains_partial_target_and_diagnostics(mysql_pair, mysql_tools, tmp_path):
    from src.runtime.framework_mysql_backup import backup_mysql_tables, restore_mysql_tables, MySQLBackupProcessError

    source, target = mysql_pair
    dump, restore, options = mysql_tools
    tables = populate(source)
    original = {table: rows(source, table) for table in tables}
    archive = tmp_path / "interrupted.sql"
    reference = backup_mysql_tables(source, tables, archive, client_options=options, dump_command=dump)
    archive.write_bytes(archive.read_bytes() + b"\nINSERT INTO absent_table VALUES (1);\n")
    raw = archive.read_bytes()
    reference = reference.model_copy(update={"archive_sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)})
    with pytest.raises(MySQLBackupProcessError) as caught:
        restore_mysql_tables(target, archive, reference, client_options=options, restore_command=restore)
    assert caught.value.returncode and caught.value.stderr and "absent_table" not in str(caught.value)
    assert {table: rows(source, table) for table in tables} == original
    assert {table: rows(target, table) for table in tables} == original
    with pytest.raises(ValueError, match="empty"):
        restore_mysql_tables(target, archive, reference, client_options=options, restore_command=restore)


def test_dump_failure_preserves_streams_and_existing_archive(mysql_pair, mysql_tools, tmp_path):
    from src.runtime.framework_mysql_backup import backup_mysql_tables, MySQLBackupProcessError

    source, _ = mysql_pair
    _, _, options = mysql_tools
    tables = populate(source)
    archive = tmp_path / "failed.sql"
    command = (sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'partial'); sys.stderr.buffer.write(b'diagnostic'); sys.exit(19)")
    with pytest.raises(MySQLBackupProcessError) as caught:
        backup_mysql_tables(source, tables, archive, client_options=options, dump_command=command)
    assert caught.value.returncode == 19
    assert caught.value.stdout == b"partial" and caught.value.stderr == b"diagnostic"
    assert not archive.exists()
    archive.write_bytes(b"existing")
    with pytest.raises(FileExistsError):
        backup_mysql_tables(source, tables, archive, client_options=options, dump_command=command)
    assert archive.read_bytes() == b"existing"


def test_independent_operator_cli_preserves_original_configuration(mysql_pair, mysql_tools, tmp_path):
    source, target = mysql_pair
    _, _, options = mysql_tools
    tables = populate(source)
    original = {table: rows(source, table) for table in tables}
    inventory = tmp_path / "private-tables.json"
    inventory.write_text(json.dumps(tables), encoding="utf-8")
    archive, reference = tmp_path / "cli.sql", tmp_path / "cli-reference.json"
    environment = {key: value for key, value in os.environ.items() if key.upper().split("__")[0] != "DATABASE"}
    environment["DATABASE"] = json.dumps(source.database.model_dump(mode="json"))
    for operation, database in (("dump", source.database.mysql_database), ("restore", target.database.mysql_database)):
        command = [sys.executable, "-m", "src.cli.framework_mysql_backup", operation,
            "--database", database, "--archive", str(archive), "--reference", str(reference),
            "--client-options", options]
        if operation == "dump":
            command += ["--tables", str(inventory)]
        if os.getenv("FRAMEWORK_BACKUP_MYSQL_CONTAINER"):
            command += ["--docker-container", os.environ["FRAMEWORK_BACKUP_MYSQL_CONTAINER"]]
        result = subprocess.run(command, env=environment, capture_output=True, timeout=60,
            cwd=Path(__file__).resolve().parents[1])
        (tmp_path / (operation + ".stdout")).write_bytes(result.stdout)
        (tmp_path / (operation + ".stderr")).write_bytes(result.stderr)
        assert result.returncode == 0, (result.stdout, result.stderr)
        safe = json.loads(result.stdout)
        assert "password" not in safe and "api_key" not in safe
    assert {table: rows(target, table) for table in tables} == original
    assert {table: rows(source, table) for table in tables} == original
    assert MySQLModelConfigStore(target).get_default_active() == MySQLModelConfigStore(source).get_default_active()


def test_successful_native_exit_without_declared_tables_is_not_restore_success(mysql_pair, mysql_tools, tmp_path):
    from src.runtime.framework_mysql_backup import backup_mysql_tables, restore_mysql_tables

    source, target = mysql_pair
    dump, restore, options = mysql_tools
    tables = populate(source)
    archive = tmp_path / "incomplete.sql"
    reference = backup_mysql_tables(source, tables, archive, client_options=options, dump_command=dump)
    # A native-valid, complete statement is not proof that the inventory exists.
    # Re-sign to reach the semantic check rather than the already-tested SHA gate.
    raw = b"SELECT 1;\n"
    archive.write_bytes(raw)
    reference = reference.model_copy(update={"archive_sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)})
    with pytest.raises(ValueError, match="declared"):
        restore_mysql_tables(target, archive, reference, client_options=options, restore_command=restore)


def test_concurrent_native_table_creation_is_never_dropped_or_overwritten(mysql_pair, mysql_tools, tmp_path, monkeypatch):
    from src.runtime import framework_mysql_backup as backup

    source, target = mysql_pair
    dump, restore, options = mysql_tools
    tables = populate(source)
    archive = tmp_path / "race.sql"
    reference = backup.backup_mysql_tables(source, tables, archive, client_options=options, dump_command=dump)
    check = backup._require_empty_database

    def concurrent(settings):
        check(settings)
        with mysql_raw_connection(settings) as conn, conn.cursor() as cur:
            cur.execute("CREATE TABLE original_models(id INT PRIMARY KEY) ENGINE=InnoDB")
            cur.execute("INSERT INTO original_models VALUES (42)")

    monkeypatch.setattr(backup, "_require_empty_database", concurrent)
    with pytest.raises(backup.MySQLBackupProcessError):
        backup.restore_mysql_tables(target, archive, reference, client_options=options, restore_command=restore)
    assert rows(target, "original_models") == [{"id": 42}]
    with mysql_raw_connection(target) as conn, conn.cursor() as cur:
        cur.execute("SHOW TABLES")
        assert len(cur.fetchall()) == 1


@pytest.mark.asyncio
async def test_quiesced_formal_mysql_relocation_preserves_original_configuration(mysql_pair, mysql_tools, tmp_path):
    from tests.framework_backup_trial import restored_formal_mysql

    settings, unused_target = mysql_pair
    tables = populate(settings)
    source = settings.model_copy(deep=True)
    original = {table: rows(source, table) for table in tables}
    # This checks the Harness lifecycle, with no API or Worker. The independent
    # production-process consumer is exercised by test_controlled_case_execution_cli.
    processes = SimpleNamespace(children=[], env={}, close=AsyncMock())
    async with restored_formal_mysql(settings, processes, tmp_path, tables=tables, tools=mysql_tools) as evidence:
        name = settings.database.mysql_database
        assert name != source.database.mysql_database
        assert evidence['original_tables'] == evidence['restored_tables']
        assert {table: rows(settings, table) for table in tables} == original
        assert MySQLModelConfigStore(settings).get_default_active() == MySQLModelConfigStore(source).get_default_active()
    assert settings.database.mysql_database == source.database.mysql_database
    assert {table: rows(source, table) for table in tables} == original
    assert evidence['source_unchanged_after_target_consumption']
    assert evidence['owned_target_removed_after_no_connections']
    with mysql_raw_connection(source) as conn, conn.cursor() as cur:
        cur.execute("SELECT SCHEMA_NAME FROM information_schema.SCHEMATA WHERE SCHEMA_NAME=%s", (name,))
        assert cur.fetchone() is None
