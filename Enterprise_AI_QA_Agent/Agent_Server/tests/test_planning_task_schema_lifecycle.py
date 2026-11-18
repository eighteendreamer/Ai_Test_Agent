"""Prepared planning tasks preserve attempts, saved responses and atomic commits."""
from __future__ import annotations

import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.postgres_identifiers import postgres_relation_parts
from src.runtime.postgres_planning_task_store import PostgresPlanningTaskStore
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.store import ContinuationLeaseLostError
from tests.test_case_plan_schema_lifecycle import (
    plan_login, planned, restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)
from tests.test_case_planning_tasks import SubmissionModel
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def planning_login(plan_login, tmp_path):
    p = plan_login
    admin, runtime = p.admin_settings, p.settings
    suffix = uuid4().hex[:16]
    admin.database.postgres_case_planning_task_table = "planning_schema_" + suffix
    admin.database.postgres_task_outbox_table = "planning_outbox_" + suffix
    for field in ("postgres_case_planning_task_table", "postgres_task_outbox_table"):
        setattr(runtime.database, field, getattr(admin.database, field))
    runtime.database.postgres_preinitialized_components = ["case_plans", "task_outbox", "planning_tasks"]
    original = PostgresPlanningTaskStore(admin)
    await original.initialize()
    await PostgresTaskOutbox(admin).initialize()
    tables = [original._table, original._outbox, *p.tables]
    source_dir = tmp_path / "planning-source"
    source_dir.mkdir()
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("ALTER TABLE {} ADD COLUMN status TEXT NOT NULL DEFAULT 'active'").format(
                sql.Identifier(p.tables[1])))
            cur.execute(sql.SQL("GRANT SELECT,UPDATE(status) ON {} TO {}").format(
                sql.Identifier(p.tables[1]), sql.Identifier(p.p.role)))
            for table in tables[:2]:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.p.role)))
            cur.execute("SELECT pg_get_serial_sequence(%s,'id') AS sequence", (original._outbox,))
            sequence = cur.fetchone()["sequence"]
            cur.execute(sql.SQL("GRANT USAGE ON SEQUENCE {} TO {}").format(
                sql.Identifier(*postgres_relation_parts(sequence)), sql.Identifier(p.p.role)))
        async with planned(source_dir, live=False) as (env, _, _, _, result, _, _):
            env.service._models = SubmissionModel()
            with postgres_connect(admin) as conn, conn.cursor() as cur:
                cur.execute(sql.SQL("INSERT INTO {} (id) VALUES (%s)").format(
                    sql.Identifier(p.tables[1])), (result.project_id,))
            yield SimpleNamespace(base=p, admin_settings=admin, settings=runtime, tables=tables,
                original=original, store=PostgresPlanningTaskStore(runtime), plans=p.store,
                seed=lambda: env.service.prepare_task(result.project_id, result.request),
                result=result, project_id=result.project_id, stream="qa:test:planning-schema:" + suffix)
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in tables[:2]:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical_planning(p):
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


async def submit(p, key, *, store=None):
    seed = await p.seed()
    return await (store or p.original).submit(project_id=p.project_id, creation_key=key, seed=seed,
        request_hash=PostgresPlanningTaskStore.request_hash(seed.plan.request), stream=p.stream)


def finished(p, claim, *, failed=False):
    checkpoint = claim.checkpoint.model_copy(deep=True)
    checkpoint.phase = "finished"
    checkpoint.plan.status = "planning_failed" if failed else p.result.status
    checkpoint.plan.summary = "controlled planning failure" if failed else p.result.summary
    checkpoint.plan.decision = None if failed else p.result.decision
    checkpoint.plan.evidence = p.result.evidence
    checkpoint.plan.rounds = p.result.rounds
    return checkpoint


@pytest.mark.asyncio
async def test_planning_readiness_preserves_response_attempts_terminals_and_runtime_resume(planning_login):
    p = planning_login
    queued = await submit(p, "original-queued")
    running = await submit(p, "original-response")
    old = await p.original.claim(p.project_id, running.id, worker_id="same-worker")
    checkpoint = old.checkpoint.model_copy(deep=True)
    checkpoint.phase = "response"
    checkpoint.plan.evidence = p.result.evidence
    checkpoint.plan.rounds = p.result.rounds
    checkpoint.response_text = p.result.decision.model_dump_json()
    checkpoint.pending_decision = p.result.decision
    checkpoint.next_round = 1
    await p.original.save_checkpoint(old, checkpoint, message="original saved response")
    terminal = []
    for key, failed in (("original-completed", False), ("original-failed", True)):
        task = await submit(p, key)
        claim = await p.original.claim(p.project_id, task.id, worker_id=key)
        terminal.append((await p.original.finish(claim, finished(p, claim, failed=failed)), claim))
    originals = await p.original.list(p.project_id)
    assert {task.status for task in originals.items} == {"queued", "running", "completed", "failed"}
    before = physical_planning(p)
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_task", (p.original._table,))
        assert not any(cur.fetchone().values())
    await p.store.initialize()
    await p.store.initialize()
    assert physical_planning(p) == before
    assert await p.store.list(p.project_id) == originals
    assert (await p.store.get_by_request(p.project_id, "original-queued")).id == queued.id
    assert await p.store.get(str(uuid4()), running.id) is None
    assert await p.store.claim(p.project_id, running.id, worker_id="other-worker") is None
    for task, claim in terminal:
        assert await p.store.claim(p.project_id, task.id, worker_id="terminal-redelivery") is None
        with pytest.raises(ContinuationLeaseLostError):
            await p.store.finish(claim, finished(p, claim, failed=task.status == "failed"))
    assert physical_planning(p) == before
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s").format(
            sql.Identifier(p.original._table)), (running.id,))
    resumed = await p.store.claim(p.project_id, running.id, worker_id="same-worker")
    assert resumed.task.attempt_no == 2 and resumed.task.deadline_at == old.task.deadline_at
    assert resumed.attempt_id != old.attempt_id and resumed.lease_token != old.lease_token
    assert resumed.checkpoint == checkpoint and resumed.seed == old.seed
    resumed_before = physical_planning(p)
    for operation in (
        p.store.heartbeat(old),
        p.store.save_checkpoint(old, checkpoint, message="late response"),
        p.store.finish(old, finished(p, old)),
    ):
        with pytest.raises(ContinuationLeaseLostError):
            await operation
    assert physical_planning(p) == resumed_before
    await p.store.heartbeat(resumed)
    result = await p.store.finish(resumed, finished(p, resumed))
    assert result.status == "completed"
    assert await p.plans.get(p.project_id, result.plan_id) == finished(p, resumed).plan
    assert await p.store.claim(p.project_id, result.id, worker_id="terminal") is None
    assert (await submit(p, "original-response", store=p.store)).id == running.id
    fresh = await submit(p, "runtime-new", store=p.store)
    assert fresh.status == "queued"
    after = physical_planning(p)
    await p.store.initialize()
    assert physical_planning(p) == after


@pytest.mark.asyncio
async def test_runtime_planning_submit_rolls_back_with_original_outbox_rejection(planning_login):
    p = planning_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_fixture_delivery CHECK (stream<>{})").format(
            sql.Identifier(p.original._outbox), sql.Literal(p.stream)))
    before = physical_planning(p)
    with pytest.raises(IntegrityError, match="reject_fixture_delivery"):
        await submit(p, "rejected", store=p.store)
    assert physical_planning(p) == before


@pytest.mark.asyncio
async def test_runtime_planning_finish_rolls_back_plan_and_terminal_together(planning_login):
    p = planning_login
    task = await submit(p, "finish-rollback", store=p.store)
    claim = await p.store.claim(p.project_id, task.id, worker_id="runtime")
    checkpoint = finished(p, claim)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_fixture_terminal CHECK(status<>'completed')").format(
            sql.Identifier(p.original._table)))
    before = physical_planning(p)
    with pytest.raises(IntegrityError, match="reject_fixture_terminal"):
        await p.store.finish(claim, checkpoint)
    assert physical_planning(p) == before
    assert await p.plans.get(p.project_id, checkpoint.plan.id) is None
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT reject_fixture_terminal").format(
            sql.Identifier(p.original._table)))
    saved = await p.store.finish(claim, checkpoint)
    assert saved.status == "completed"
    assert await p.plans.get(p.project_id, saved.plan_id) == checkpoint.plan


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "seed", "checkpoint", "attempts", "lease_token",
    "deadline_at", "plan_id", "key", "scope_key"])
async def test_planning_missing_schema_contract_is_not_repaired(planning_login, damage):
    p = planning_login
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original._table)))
        elif damage in {"seed", "checkpoint", "attempts", "lease_token", "deadline_at", "plan_id"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.original._table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s",
                (p.original._table, "p" if damage == "key" else "u"))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.original._table), sql.Identifier(name)))
    before = physical_planning(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_planning(p) == before


def test_planning_tasks_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["planning_tasks"])
    assert config.postgres_preinitialized_components == ["planning_tasks"]
