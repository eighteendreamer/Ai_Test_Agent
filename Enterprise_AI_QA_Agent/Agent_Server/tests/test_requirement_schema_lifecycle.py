"""Prepared requirements retain explicit decisions and append-only confirmations."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_requirement_store import PostgresRequirementStore, review_request_hash
from src.runtime.postgres_requirement_coverage_store import coverage_request_hash
from src.runtime.postgres_requirement_execution_store import execution_request_hash
from src.schemas.document_impact_batches import DocumentImpactTextCitation
from src.schemas.document_impact_calls import DocumentImpactCallObject
from src.schemas.document_impact_responses import DocumentImpactResponseCheckpoint, DocumentImpactRuleCandidate
from src.schemas.document_impact_workflow import DocumentImpactDiscoveredRule, DocumentImpactRuleOrigin
from src.schemas.requirements import RequirementReviewRequest, RequirementReviewSource, RequirementCoverageRequest
from src.schemas.requirement_execution import RequirementExecutionRequest
from tests.test_document_impact_schema_lifecycle import (
    impact_login, difference_login, parse_login, document_login, document_version, physical_parse,
    submit as impact_submit, prepared, snapshot as impact_snapshot, call, object_metadata,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)


@pytest_asyncio.fixture
async def requirement_login(impact_login):
    p = impact_login
    task = await impact_submit(p, "requirement-original-impact")
    claim = await p.original.claim(p.seed.project_id, task.id, worker_id="original-impact")
    _, manifest, _ = await prepared(p, claim)
    record = await call(p, claim, 0)
    assert (await p.original.calls.start(claim, record.id))[1]
    response = DocumentImpactCallObject(**object_metadata({"scope": "schema metadata only"}, task.id + "/response"))
    await p.original.calls.save_response(claim, record.id, response, "received")
    check = DocumentImpactResponseCheckpoint(task_id=task.id, call_id=record.id,
        request_sha256=record.request.sha256, response_sha256=response.sha256, manifest_sha256=manifest.sha256,
        result=DocumentImpactCallObject(**object_metadata({"scope": "schema assessment"}, task.id + "/check")),
        created_at=datetime.now(timezone.utc))
    await p.original.responses.save(claim, check)
    snapshot = impact_snapshot(p, claim, manifest)
    await p.original.save_snapshot_checkpoint(claim, snapshot)
    await p.original.finish(claim)
    source = p.manifest.sources[0]
    text = p.envelope.input.old.result.text
    candidate = DocumentImpactRuleCandidate(key="schema-explicit-review", kind="modified",
        summary="Fixture review source", reason="Persistent scope only; no semantic model judgement",
        document_citations=[DocumentImpactTextCitation(source_id=source.id, text_sha256=source.text_sha256,
            start_char=0, end_char=len(text), quote=text)])
    rule = DocumentImpactDiscoveredRule(id="a" * 64, candidate=candidate,
        origins=[DocumentImpactRuleOrigin(checkpoint=check, local_key=candidate.key)])
    evidence = RequirementReviewSource(snapshot_id=snapshot.id, task_id=task.id, snapshot_sha256=snapshot.sha256,
        input_sha256=snapshot.input_sha256, manifest_sha256=snapshot.manifest_sha256, rule=rule,
        case_assessments=[], case_checkpoints=[check], basis_limitations=["schema metadata fixture"],
        analysis_status="partial")
    original = PostgresRequirementStore(p.admin_settings)
    await original.initialize()
    p.settings.database.postgres_preinitialized_components.append("requirements")
    try:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in original.tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.base.p.role)))
        yield SimpleNamespace(base=p.base, admin_settings=p.admin_settings, settings=p.settings,
            original=original, store=PostgresRequirementStore(p.settings), source=evidence,
            tables=[*original.tables, *p.tables], project_id=p.seed.project_id, document_id=p.seed.document_id)
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in original.tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


def request(p, key, **changes):
    return RequirementReviewRequest(request_id=key, rule_id=p.source.rule.id, decision="accept",
        note="Explicit schema fixture decision", change="modified", title="Fixed requirement",
        statement="Preserve original requirement statement",
        points=[{"key": "original-point", "description": "Preserve this stable point"}], **changes)


async def save(p, value, *, store=None):
    return await (store or p.original).save_review(p.project_id, p.document_id, value, p.source,
        review_request_hash(p.document_id, p.source.snapshot_id, value))


async def coverage(p, version, key, *, store=None, previous=None):
    target = (store or p.original).coverage
    value = RequirementCoverageRequest(request_id=key, expected_coverage_id=previous,
        note="Empty explicit coverage remains uncovered", case_links=[])
    return await target.save(p.project_id, p.document_id, version.requirement_id, version.id, value,
        coverage_request_hash(p.document_id, version.requirement_id, version.id, value))


async def execution(p, version, key, coverage_id, *, store=None, previous=None):
    target = (store or p.original).execution
    value = RequirementExecutionRequest(request_id=key, coverage_id=coverage_id,
        expected_execution_id=previous, note="Empty confirmation proves no execution", checks=[])
    return await target.save(p.project_id, p.document_id, version.requirement_id, version.id, value,
        execution_request_hash(p.document_id, version.requirement_id, version.id, value))


@pytest.mark.asyncio
async def test_requirement_readiness_preserves_versions_reviews_and_confirmation_history(requirement_login):
    p = requirement_login
    first_request = request(p, "original-first")
    first = await save(p, first_request)
    v1 = first.requirement_version
    second_request = request(p, "original-second", expected_review_id=first.id,
        requirement_id=v1.requirement_id, expected_version_id=v1.id)
    second = await save(p, second_request)
    v2 = second.requirement_version
    deferred = RequirementReviewRequest(request_id="original-defer", rule_id=p.source.rule.id,
        decision="defer", note="Keep original unresolved decision", expected_review_id=second.id)
    deferred = await save(p, deferred)
    assert deferred.requirement_version is None
    cov1 = await coverage(p, v1, "coverage-first")
    cov2 = await coverage(p, v1, "coverage-second", previous=cov1.id)
    exe1 = await execution(p, v1, "execution-first", cov1.id)
    exe2 = await execution(p, v1, "execution-second", cov1.id, previous=exe1.id)
    assert not cov2.case_links and not exe2.checks, "This fixture must not claim coverage or execution"
    assert v2.parent_version_id == v1.id and v2.points[0].id == v1.points[0].id
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_review", (p.original._reviews,))
        assert not any(cur.fetchone().values())
    before = physical_parse(p)
    await p.store.initialize()
    await p.store.initialize()
    await p.store.coverage.initialize()
    await p.store.execution.initialize()
    assert physical_parse(p) == before
    record, versions = await p.store.get_requirement(p.project_id, p.document_id, v1.requirement_id)
    assert versions == [v1, v2] and record.current_version_id == v2.id
    assert (await p.store.list_reviews(p.project_id, p.document_id, p.source.snapshot_id)).items == [first, second, deferred]
    assert (await save(p, first_request, store=p.store)) == first
    assert (await p.store.coverage.list_reviews(p.project_id, p.document_id, v1.requirement_id, v1.id)).items == [cov2, cov1]
    assert (await p.store.execution.list_reviews(p.project_id, p.document_id, v1.requirement_id, v1.id)).items == [exe2, exe1]
    assert await coverage(p, v1, "coverage-first", store=p.store) == cov1
    assert await execution(p, v1, "execution-first", cov1.id, store=p.store) == exe1
    with pytest.raises(ValueError, match="同一需求评审请求"):
        await save(p, first_request.model_copy(update={"note": "changed"}), store=p.store)
    assert physical_parse(p) == before
    third_request = request(p, "runtime-third", expected_review_id=deferred.id,
        requirement_id=v1.requirement_id, expected_version_id=v2.id)
    third = await save(p, third_request, store=p.store)
    assert third.requirement_version.parent_version_id == v2.id
    assert third.requirement_version.points[0].id == v1.points[0].id
    assert (await coverage(p, v1, "runtime-coverage", store=p.store, previous=cov2.id)).revision == 3
    assert (await execution(p, v1, "runtime-execution", cov1.id, store=p.store, previous=exe2.id)).revision == 3
    with pytest.raises(KeyError):
        await p.store.get_requirement(str(uuid4()), p.document_id, v1.requirement_id)
    after = physical_parse(p)
    await p.store.initialize()
    assert physical_parse(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    *((kind, damage) for kind in ("requirements", "versions", "reviews", "coverage", "execution")
        for damage in ("missing", "record", "key")),
    ("versions", "scope_key"), ("reviews", "request_key"), ("reviews", "revision_key"),
    ("coverage", "request_key"), ("coverage", "revision_key"),
    ("execution", "request_key"), ("execution", "revision_key"),
])
async def test_requirement_schema_contract_is_verified_without_maintenance_repair(requirement_login, relation, damage):
    p = requirement_login
    target = p.original
    table = {"requirements": target._requirements, "versions": target._versions,
        "reviews": target._reviews, "coverage": target.coverage.table, "execution": target.execution.table}[relation]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage in {"missing", "key"} and relation in {"requirements", "versions"}:
            for dependent in (target.execution.table, target.coverage.table,
                *([target._versions] if relation == "requirements" else [])):
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(dependent)))
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage == "record":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN record").format(sql.Identifier(table)))
        else:
            cur.execute("SELECT c.conname,ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num,ord) "
                "JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.num ORDER BY k.ord) AS columns "
                "FROM pg_constraint c WHERE c.conrelid=to_regclass(%s) AND c.contype=%s",
                (table, "p" if damage == "key" else "u"))
            keys = cur.fetchall()
            expected = (("requirement_id", "version") if relation == "versions" else
                ("project_id", "request_id") if damage == "request_key" else
                ("snapshot_id", "rule_id", "review_number") if relation == "reviews" else
                ("requirement_version_id", "revision"))
            name = keys[0]["conname"] if damage == "key" else next(
                row["conname"] for row in keys if tuple(row["columns"]) == expected)
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
    before = physical_parse(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_parse(p) == before


@pytest.mark.asyncio
async def test_runtime_requirement_review_failure_rolls_back_record_and_version(requirement_login):
    p = requirement_login
    await p.store.initialize()
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_schema_review CHECK(request_id<>'rejected')").format(
            sql.Identifier(p.original._reviews)))
    before = physical_parse(p)
    with pytest.raises(IntegrityError, match="reject_schema_review"):
        await save(p, request(p, "rejected"), store=p.store)
    assert physical_parse(p) == before
    assert await p.store.get_by_request(p.project_id, "rejected") is None


def test_requirements_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["requirements"])
    assert config.postgres_preinitialized_components == ["requirements"]
