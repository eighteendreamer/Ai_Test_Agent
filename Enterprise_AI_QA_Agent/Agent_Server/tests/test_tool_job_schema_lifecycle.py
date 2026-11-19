"""Prepared ToolJobs retain status, original outputs and inline artifacts."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.application.runtime.tool_job_service import ToolJobService
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.agent import ToolDescriptor
from src.schemas.tool_job import ToolArtifactRecord, ToolJobStatus
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def tool_login(restricted_checkpoint_login):
    p = restricted_checkpoint_login
    admin = p.h.settings.model_copy(deep=True)
    runtime = p.settings.model_copy(deep=True)
    suffix = uuid4().hex[:16]
    tables = ["tool_artifact_schema_" + suffix, "tool_job_schema_" + suffix]
    for settings in (admin, runtime):
        settings.database.postgres_tool_job_table = tables[1]
        settings.database.postgres_tool_artifact_table = tables[0]
    original = PostgresToolJobStore(admin)
    await original.initialize()
    runtime.database.postgres_preinitialized_components = ["tool_jobs"]
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.role)))
        yield SimpleNamespace(p=p, admin_settings=admin, settings=runtime, original=original,
            store=PostgresToolJobStore(runtime), tables=tables)
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_tools(p):
    schema = _postgres_schema(p.admin_settings)["tables"]
    result = {}
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        for table in p.tables:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                    sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            result[table] = oid, schema.get(table), hashlib.sha256(json.dumps(rows).encode()).hexdigest()
    return result


def job(p, *, status=ToolJobStatus.queued):
    service = ToolJobService(p.original)
    tool = ToolDescriptor(key="fixture.schema", name="Schema fixture", category="test",
        description="Storage metadata only, no tool handler or network dispatch")
    record = service.build_job(tool, "call-" + uuid4().hex, "session-" + uuid4().hex,
        "turn-" + uuid4().hex, "trace-" + uuid4().hex,
        {"values": [0, False, None], "nested": {"原始": "保持"}}, metadata={"fixture": "schema"})
    return record.model_copy(update={"status": status})


def artifact(record):
    content = json.dumps({"values": [0, False, None], "原始": "inline fixture"}, ensure_ascii=False)
    return ToolArtifactRecord(id=str(uuid4()), tool_job_id=record.id, session_id=record.session_id,
        turn_id=record.turn_id, trace_id=record.trace_id, tool_key=record.tool_key,
        artifact_type="json", path="schema-fixture.json", created_at=datetime.utcnow(),
        metadata={"fixture": "inline", "__storage_mode": "inline_text", "__content_text": content})


@pytest.mark.asyncio
async def test_tool_readiness_preserves_all_original_states_outputs_and_inline_artifacts(tool_login):
    p = tool_login
    records = [await p.original.save_job(job(p, status=status)) for status in ToolJobStatus]
    running = await p.original.save_job(job(p))
    claimed = await p.original.claim_job_execution(running.id)
    service = ToolJobService(p.original)
    output = {"summary": "Saved return fixture", "body": {"zero": 0, "false": False, "null": None}}
    observed = await service.observe_output(running.id, status="completed", output_payload=output)
    stored_artifact = artifact(observed)
    await p.original.save_artifact(stored_artifact)
    expected = await p.original.list_jobs()
    before = physical_tools(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        for table in p.tables:
            cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
                "has_table_privilege(current_user,%s,'DELETE') AS delete_tool", (table,))
            assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_tools(p) == before
    assert await p.store.list_jobs() == expected
    assert {record.status for record in records} == set(ToolJobStatus)
    assert await p.store.get_artifact(stored_artifact.id) == stored_artifact
    assert await p.store.list_artifacts(tool_job_id=running.id) == [stored_artifact]
    assert await p.store.list_artifacts_for_sessions([running.session_id, running.session_id]) == [stored_artifact]
    assert await p.store.list_jobs(session_id=running.session_id) == [observed]
    assert await p.store.list_latest_jobs_for_sessions([running.session_id], [running.tool_key]) == [observed]
    assert physical_tools(p) == before
    replacement = running.model_copy(update={"input_payload": {"changed": True}})
    assert await p.store.create_job_if_absent(replacement) == observed
    assert await p.store.claim_job_execution(running.id) is None
    resumed = await ToolJobService(p.store).recover_observed_output(running.id, reason="schema fixture delivery interrupted")
    assert resumed.status == ToolJobStatus.partial and resumed.output_payload["body"] == output["body"]
    assert resumed.metadata["execution_owner_token"] == claimed.metadata["execution_owner_token"]
    assert resumed.metadata["tool_output_observation"] == observed.metadata["tool_output_observation"]
    assert resumed.artifact_count == 1
    assert await p.store.claim_job_execution(running.id) is None
    assert await p.store.get_artifact(stored_artifact.id) == stored_artifact
    after = physical_tools(p)
    await p.store.initialize()
    assert physical_tools(p) == after


@pytest.mark.asyncio
async def test_runtime_tool_execution_token_and_terminal_state_are_preserved(tool_login):
    p = tool_login
    await p.store.initialize()
    created = await p.store.create_job_if_absent(job(p))
    claimed = await p.store.claim_job_execution(created.id)
    assert claimed.status == ToolJobStatus.running and claimed.started_at is not None
    token = claimed.metadata["execution_owner_token"]
    before = physical_tools(p)
    assert await p.store.heartbeat_job_execution(created.id, "stale") is None
    assert await p.store.finish_job_execution(created.id, status=ToolJobStatus.completed,
        output_payload={"stale": True}, summary="stale", error_message=None, owner_token="stale") is None
    assert physical_tools(p) == before
    assert await p.store.heartbeat_job_execution(created.id, token) is not None
    finished = await p.store.finish_job_execution(created.id, status=ToolJobStatus.completed,
        output_payload={"values": [0, False, None]}, summary="Storage fixture", error_message=None, owner_token=token)
    assert finished.status == ToolJobStatus.completed and finished.metadata["execution_owner_token"] == token
    before = physical_tools(p)
    assert await p.store.claim_job_execution(created.id) is None
    assert await p.store.heartbeat_job_execution(created.id, token) is None
    assert await p.store.finish_job_execution(created.id, status=ToolJobStatus.completed,
        output_payload={"changed": True}, summary="replay", error_message=None, owner_token=token) is None
    assert physical_tools(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    ("job", "missing"), ("artifact", "missing"), ("job", "metadata"), ("job", "input_payload"),
    ("artifact", "storage_mode"), ("artifact", "content_text"), ("job", "key"), ("artifact", "key"),
    ("job", "deferred"), ("artifact", "deferred"),
])
async def test_tool_schema_contract_is_checked_without_repair(tool_login, relation, damage):
    p = tool_login
    table = p.tables[1] if relation == "job" else p.tables[0]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"metadata", "input_payload", "storage_mode", "content_text"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
            if damage == "deferred":
                cur.execute(sql.SQL("ALTER TABLE {} ADD PRIMARY KEY (id) DEFERRABLE INITIALLY DEFERRED").format(
                    sql.Identifier(table)))
    before = physical_tools(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_tools(p) == before


@pytest.mark.asyncio
async def test_runtime_tool_caller_transaction_rolls_back_all_original_job_writes(tool_login):
    p = tool_login
    await p.store.initialize()
    first, second = job(p), job(p)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT fixture_second_rejected CHECK (id <> {})").format(
            sql.Identifier(p.tables[1]), sql.Literal(second.id)))
    before = physical_tools(p)
    with pytest.raises(IntegrityError):
        with postgres_connect(p.settings) as conn, conn.cursor() as cur:
            p.store.save_job_in_transaction(cur, first)
            p.store.save_job_in_transaction(cur, second)
    assert physical_tools(p) == before
    assert await p.store.get_job(first.id) is None


def test_tool_jobs_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["tool_jobs"])
    assert config.postgres_preinitialized_components == ["tool_jobs"]
