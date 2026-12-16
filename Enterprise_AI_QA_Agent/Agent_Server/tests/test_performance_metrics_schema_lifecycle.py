"""Prepared performance history uses original DML without runtime maintenance."""
from __future__ import annotations

import asyncio
from datetime import datetime,timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
from pydantic import ValidationError
import pytest
import pytest_asyncio

from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.application.projects.project_store import PostgresProjectStore
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.modes.performance_testing_mode.plan_state import PerfMetrics,PerfRun,PerfStageMetrics
from src.schemas.project import ProjectRecord
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login,checkpoint_harness,harness,backup_databases,postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


@pytest_asyncio.fixture
async def metrics_login(restricted_checkpoint_login):
    p=restricted_checkpoint_login
    admin=p.h.settings.model_copy(deep=True)
    runtime=p.settings.model_copy(deep=True)
    table="perf_schema_"+uuid4().hex[:16]
    for settings in (admin,runtime):
        settings.database.postgres_perf_runs_table=table
    original=PerfMetricsStore(admin)
    assert await original.initialize()
    # Assignment deliberately exercises the reader before the configuration
    # Literal supports the new opt-in; the separate config test checks parsing.
    runtime.database.postgres_preinitialized_components=["performance_metrics"]
    now=datetime.now(timezone.utc)
    project=await PostgresProjectStore(admin).create(ProjectRecord(
        id=str(uuid4()),project_key="perf-schema-"+uuid4().hex,name="Prepared metrics",
        created_at=now,updated_at=now))
    with postgres_connect(admin) as connection,connection.cursor() as cursor:
        cursor.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
            sql.Identifier(table),sql.Identifier(p.role)))
    try:
        yield SimpleNamespace(p=p,admin=admin,settings=runtime,table=table,original=original,
            store=PerfMetricsStore(runtime),project=project)
    finally:
        with postgres_connect(admin) as connection,connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def physical(p):
    schema=_postgres_schema(p.admin)["tables"].get(p.table)
    with postgres_connect(p.admin) as connection,connection.cursor() as cursor:
        cursor.execute("SELECT to_regclass(%s)::oid AS oid",(p.table,))
        oid=cursor.fetchone()["oid"]
        rows=[]
        if oid:
            cursor.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(
                sql.Identifier(p.table)))
            rows=[row["value"] for row in cursor.fetchall()]
    return oid,schema,hashlib.sha256(json.dumps(rows).encode()).hexdigest()


@pytest.mark.asyncio
async def test_same_run_cannot_replace_a_failed_measurement_or_publish_a_baseline(metrics_login):
    # §1295 load-missing, actual k6 exit 0 and passing SLA but missing dependency.
    # postgres-metrics.json SHA256 1d5a0f0d0c1e5da0f9be1c9460c3f175fc44f54809b3557cf624825db61a8e5a
    p=metrics_login
    run=PerfRun(run_id="perf-run-826f5690",plan_id="",engine="k6",backend="docker",status="completed",
        started_at="2026-12-16T02:25:27.086987",completed_at="2026-12-16T02:25:30.602648")
    metrics=PerfMetrics(samples=10,throughput_tps=9.433315761644508,avg_ms=1.6257056000000003,
        min_ms=1.317339,max_ms=2.300173,p50_ms=1.559279,p90_ms=1.9127005,
        p95_ms=2.1064367499999994,p99_ms=2.26142575,error_rate=0.0)
    url="http://127.0.0.1:59269/missing"

    async def save(candidate=run,values=metrics,verdict="fail"):
        return await p.store.save_run(candidate,values,verdict,url,"regression",project_id=p.project.id)

    assert await save()
    before=physical(p)
    assert await PerfMetricsStore(p.settings).save_run(run,metrics,"fail",url,"regression",project_id=p.project.id)
    accepted={
        "verdict":await save(verdict="pass"),
        "metrics":await save(values=metrics.model_copy(update={"samples":11})),
        "missing_metrics":await save(values=None),
        "status":await save(run.model_copy(update={"status":"running"})),
        "start":await save(run.model_copy(update={"started_at":run.completed_at})),
        "end":await save(run.model_copy(update={"completed_at":None})),
    }
    assert not any(accepted.values()),accepted
    assert physical(p)==before
    assert await p.store.get_baseline(url,project_id=p.project.id) is None
    assert [r["verdict"] for r in await p.store.list_runs(project_id=p.project.id)]==["fail"]


@pytest.mark.asyncio
async def test_conflicting_first_reports_have_one_immutable_winner(metrics_login):
    p=metrics_login
    run=PerfRun(run_id="race-"+uuid4().hex,plan_id="race",status="completed")
    url="http://127.0.0.1/owned"
    async def save(verdict):
        return await p.store.save_run(run,None,verdict,url,project_id=p.project.id)

    assert await p.store.initialize()
    outcomes=await asyncio.gather(save("fail"),save("pass"))
    assert sum(outcomes)==1
    winner="fail" if outcomes[0] else "pass"
    assert await save(winner)
    assert [r["verdict"] for r in await p.store.list_runs(project_id=p.project.id)]==[winner]


@pytest.mark.asyncio
async def test_metrics_readiness_retains_history_and_original_runtime_dml(metrics_login):
    p=metrics_login
    run=PerfRun(run_id="original-"+uuid4().hex,plan_id="plan-original",status="completed")
    metrics=PerfMetrics(samples=7,p95_ms=3,stages=[PerfStageMetrics(
        stage_index=0,from_target=0,target=2,duration_seconds=1,start_offset_ms=0,end_offset_ms=1000,
        samples=1,successful_samples=1,error_count=0,error_rate=0,throughput_tps=1,
        status_codes={"200":1},min_ms=3,avg_ms=3,max_ms=3,p50_ms=3,p90_ms=3,p95_ms=3,p99_ms=3)])
    assert await p.original.save_run(run,metrics,"pass","http://127.0.0.1/owned",project_id=p.project.id)
    before=physical(p)
    assert await p.store.initialize()
    assert await p.store.initialize() and physical(p)==before
    assert await p.store.get_baseline("http://127.0.0.1/owned",project_id=p.project.id)==metrics
    assert [value["run_id"] for value in await p.store.list_runs(project_id=p.project.id)]==[run.run_id]
    assert await p.store.list_ai_stream_reports(project_id=p.project.id)==[]
    assert physical(p)==before
    other=PerfRun(run_id="runtime-"+uuid4().hex,plan_id="plan-runtime",status="completed")
    assert await p.store.save_run(other,metrics,"baseline","http://127.0.0.1/runtime",project_id=p.project.id)
    assert physical(p)[:2]==before[:2]
    fresh=PerfMetricsStore(p.settings)
    saved=physical(p)
    assert await fresh.initialize() and physical(p)==saved
    assert {value["run_id"] for value in await fresh.list_runs(project_id=p.project.id)}=={run.run_id,other.run_id}
    assert physical(p)==saved


@pytest.mark.asyncio
@pytest.mark.parametrize("damage",["missing","project_id","source_kind","source_json","key","deferred"])
async def test_metrics_unprepared_contract_is_visible_and_never_repaired(metrics_login,damage,caplog):
    p=metrics_login
    with postgres_connect(p.admin) as connection,connection.cursor() as cursor:
        if damage=="missing":
            cursor.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.table)))
        elif damage in {"project_id","source_kind","source_json"}:
            cursor.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(
                sql.Identifier(p.table),sql.Identifier(damage)))
        else:
            cursor.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'",(p.table,))
            name=cursor.fetchone()["conname"]
            cursor.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(p.table),sql.Identifier(name)))
            if damage=="deferred":
                cursor.execute(sql.SQL("ALTER TABLE {} ADD UNIQUE(run_id) DEFERRABLE").format(sql.Identifier(p.table)))
    before=physical(p)
    assert await p.store.initialize() is False and not p.store._initialized
    assert physical(p)==before
    assert any(value.message=="postgres_preinitialized_relation_unavailable" for value in caplog.records)
    assert any(value.message=="performance_metrics_initialize_failed" for value in caplog.records)


@pytest.mark.asyncio
async def test_metrics_equivalent_immediate_conflict_key_is_accepted_without_repair(metrics_login):
    p=metrics_login
    with postgres_connect(p.admin) as connection,connection.cursor() as cursor:
        cursor.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'",(p.table,))
        name=cursor.fetchone()["conname"]
        cursor.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(p.table),sql.Identifier(name)))
        cursor.execute(sql.SQL("CREATE UNIQUE INDEX {} ON {} (run_id) INCLUDE(plan_id)").format(
            sql.Identifier("equivalent_"+uuid4().hex[:12]),sql.Identifier(p.table)))
    before=physical(p)
    assert await p.store.initialize() and physical(p)==before


def test_performance_metrics_component_is_explicit_and_unknown_names_stay_rejected():
    assert DatabaseConfig(redis_url="redis://127.0.0.1:1/0").postgres_preinitialized_components==[]
    assert DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["performance_metrics"]).postgres_preinitialized_components==[
        "performance_metrics"]
    with pytest.raises(ValidationError):
        DatabaseConfig(redis_url="redis://127.0.0.1:1/0",postgres_preinitialized_components=["performance_metrics_typo"])
