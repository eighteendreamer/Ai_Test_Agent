"""Prepared explicit environment decisions keep unknown scope and revoke history."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio

from src.application.projects.business_environment_service import BusinessEnvironmentService
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_business_applicability_store import PostgresBusinessApplicabilityStore
from src.runtime.postgres_business_environment_store import (
    PostgresBusinessEnvironmentStore, environment_digest, environment_identity, environment_request_digest,
)
from src.schemas.business_applicability import BusinessApplicabilityRequest
from src.schemas.business_environment import (
    TARGET_CONFIG_KEY, BusinessEnvironmentCreateRequest, BusinessEnvironmentCaptureRequest,
    BusinessEnvironmentSnapshot, BusinessTargetConfiguration,
)
from tests.test_requirement_schema_lifecycle import (
    requirement_login, impact_login, difference_login, parse_login, document_login, document_version, physical_parse,
    request as requirement_request, save as save_requirement,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)


@pytest_asyncio.fixture
async def applicability_login(requirement_login):
    p = requirement_login
    review = await save_requirement(p, requirement_request(p, "applicability-original-requirement"))
    version = review.requirement_version
    environments = PostgresBusinessEnvironmentStore(p.admin_settings)
    await environments.initialize()
    original = PostgresBusinessApplicabilityStore(requirements=p.original, environments=environments)
    await original.initialize()
    p.settings.database.postgres_preinitialized_components += ["business_environments", "business_applicability"]
    try:
        registrations, snapshots = [], []
        for index in range(2):
            registered = await environments.register(p.project_id,
                BusinessEnvironmentCreateRequest(request_id=f"schema-register-{index}", environment_key=f"schema-{index}"))
            payload = BusinessTargetConfiguration(display_name="Schema target metadata",
                base_url=f"http://127.0.0.1:1/schema-{index}")
            # Reuse the actual configuration decoder; this is a metadata
            # record, with no MySQL write or target request in this fixture.
            config = BusinessEnvironmentService._configuration(p.project_id, registered.id,
                SimpleNamespace(config_key=TARGET_CONFIG_KEY, scope_key=registered.id, revision=1,
                    payload=payload.model_dump(mode="json")))
            capture = BusinessEnvironmentCaptureRequest(request_id=f"schema-capture-{index}",
                expected_config_revision=config.revision, expected_config_sha256=config.sha256)
            snapshot = BusinessEnvironmentSnapshot(id=environment_identity(p.project_id, "capture", capture.request_id),
                project_id=p.project_id, environment_id=registered.id, environment_key=registered.request.environment_key,
                registration_request_sha256=registered.request_sha256, request=capture,
                request_sha256=environment_request_digest(p.project_id, "capture", capture, registered.id),
                configuration=config, captured_at=datetime.now(timezone.utc), sha256="0" * 64)
            snapshot.sha256 = environment_digest(snapshot.model_dump(mode="json", exclude={"sha256"}))
            snapshots.append(await environments.capture(snapshot))
            registrations.append(registered)
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in (original.table, *environments.tables):
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.base.p.role)))
        runtime_env = PostgresBusinessEnvironmentStore(p.settings)
        yield SimpleNamespace(base=p.base, admin_settings=p.admin_settings, settings=p.settings,
            original=original, store=PostgresBusinessApplicabilityStore(requirements=p.store, environments=runtime_env),
            tables=[original.table, *environments.tables, *p.tables], version=version,
            project_id=p.project_id, document_id=p.document_id, environments=environments,
            registrations=registrations, snapshots=snapshots)
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in (original.table, *environments.tables):
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def request(p, key, *, index=0, previous=None, revoke=False):
    return BusinessApplicabilityRequest(request_id=key, document_id=p.document_id,
        requirement_id=p.version.requirement_id, requirement_version_id=p.version.id,
        expected_snapshot_sha256=p.snapshots[index].sha256, expected_requirement_sha256=p.version.content_sha256,
        coverage_id="initial", expected_coverage_sha256=p.version.content_sha256,
        expected_review_id=previous, action="revoke" if revoke else "review",
        note="Explicit schema fixture; no deployment observation",
        points=[] if revoke else [{"point_key": "original-point", "status": "unknown",
            "note": "No target request was sent", "observation_indexes": []}])


async def save(p, value, *, index=0, store=None):
    return await (store or p.original).save(p.project_id, p.registrations[index].id, p.snapshots[index].id, value)


@pytest.mark.asyncio
async def test_applicability_readiness_preserves_unknown_scope_revoke_and_runtime_replay(applicability_login):
    p = applicability_login
    first_request = request(p, "original-first")
    first = await save(p, first_request)
    second = await save(p, request(p, "original-second", previous=first.id))
    revoked = await save(p, request(p, "original-revoke", previous=second.id, revoke=True))
    peer = await save(p, request(p, "other-environment", index=1), index=1)
    assert first.request.points[0].status == "unknown" and not first.observations and not first.cases
    assert first.snapshot.deployment_status == peer.snapshot.deployment_status == "unknown"
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_decision", (p.original.table,))
        assert not any(cur.fetchone().values())
    before = physical_parse(p)
    await p.store.initialize()
    await p.store.initialize()
    assert physical_parse(p) == before
    page = await p.store.read(p.project_id, p.registrations[0].id, p.snapshots[0].id)
    assert page.items == [revoked, second, first]
    assert (await p.store.read(p.project_id, p.registrations[1].id, p.snapshots[1].id)).items == [peer]
    assert not (await p.store.read(str(uuid4()), p.registrations[0].id, p.snapshots[0].id)).items
    assert await save(p, first_request, store=p.store) == first
    with pytest.raises(ValueError, match="同一环境适用请求"):
        await save(p, first_request.model_copy(update={"note": "changed"}), store=p.store)
    assert physical_parse(p) == before
    next_request = request(p, "runtime-concurrent", previous=revoked.id)
    replies = await asyncio.gather(*(save(p, next_request, store=p.store) for _ in range(3)))
    assert replies == [replies[0]] * 3 and replies[0].revision == 4
    assert replies[0].snapshot == first.snapshot and replies[0].requirement_version == p.version
    assert replies[0].request.points[0].status == "unknown" and not replies[0].observations
    await p.environments.archive(p.project_id, p.registrations[0].id)
    assert await save(p, first_request, store=p.store) == first
    after_archive = physical_parse(p)
    with pytest.raises(ValueError, match="已归档"):
        await save(p, request(p, "archived-new", previous=replies[0].id), store=p.store)
    assert physical_parse(p) == after_archive
    await p.store.initialize()
    assert physical_parse(p) == after_archive


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["missing", "record", "snapshot_id", "requirement_version_id",
    "key", "request_key", "revision_key"])
async def test_applicability_schema_contract_is_not_repaired(applicability_login, damage):
    p = applicability_login
    table = p.original.table
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"record", "snapshot_id", "requirement_version_id"}:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
        else:
            cur.execute("SELECT c.conname,ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num,ord) "
                "JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.num ORDER BY k.ord) AS columns "
                "FROM pg_constraint c WHERE c.conrelid=to_regclass(%s) AND c.contype=%s",
                (table, "p" if damage == "key" else "u"))
            keys = cur.fetchall()
            expected = ("project_id", "request_id") if damage == "request_key" else ("snapshot_id", "requirement_version_id", "revision")
            name = keys[0]["conname"] if damage == "key" else next(
                row["conname"] for row in keys if tuple(row["columns"]) == expected)
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
    before = physical_parse(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_parse(p) == before


def test_business_applicability_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["business_applicability"])
    assert config.postgres_preinitialized_components == ["business_applicability"]
