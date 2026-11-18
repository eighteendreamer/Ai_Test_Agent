"""Prepared impact schemas retain input, inference ledgers and fenced history."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.application.documents.impact_batches import DocumentImpactBatches
from src.application.documents.impact_calls import DocumentImpactCallService
from src.application.documents.impact_reasoning_plan import DocumentImpactReasoningPlans
from src.application.documents.impact_response_protocol import capture_impact_response_protocol
from src.application.documents.impact_sources import impact_record_hash
from src.application.documents.impact_workflow import capture_impact_workflow_protocol
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_document_impact_store import PostgresDocumentImpactStore
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.document_impact import (
    DocumentImpactInput, DocumentImpactInputCheckpoint, DocumentImpactInputEnvelope,
    DocumentImpactPolicy, DocumentImpactSettingsRecord, DocumentImpactSourceSeed,
    DocumentImpactSnapshot, DocumentImpactTaskRequest,
)
from src.schemas.document_impact_batches import (
    DocumentImpactBatchPolicy, DocumentImpactBatchSettings, DocumentImpactManifestCheckpoint,
)
from src.schemas.document_impact_calls import (
    DocumentImpactCallObject, DocumentImpactCallSelection, DocumentImpactInvocationPolicy,
    DocumentImpactInvocationSettings, DocumentImpactInvocationSnapshot, DocumentImpactTokenEstimate,
)
from src.schemas.document_impact_reasoning import (
    DocumentImpactReasoningCheckpoint, DocumentImpactReasoningPolicy, DocumentImpactReasoningSettings,
)
from src.schemas.document_impact_responses import DocumentImpactResponseCheckpoint
from tests.test_document_difference_schema_lifecycle import (
    difference_login, parse_login, document_login, document_version, physical_parse,
    submit as difference_submit, snapshot as difference_snapshot,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)


def encoded(value):
    body = value.model_dump(mode="json") if hasattr(value, "model_dump") else value
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def object_metadata(value, name):
    raw = encoded(value)
    return {"storage_uri": "fixture://impact-metadata-only/" + name,
        "sha256": hashlib.sha256(raw).hexdigest(), "size_bytes": len(raw)}


@pytest_asyncio.fixture
async def impact_login(difference_login):
    p = difference_login
    task = await difference_submit(p, "impact-original-difference")
    claim = await p.original.claim(p.seed.project_id, task.id, worker_id="original-comparison")
    diff = difference_snapshot(p, claim)
    await p.original.save_snapshot_checkpoint(claim, diff)
    await p.original.finish(claim)
    suffix = uuid4().hex[:16]
    cases, versions = "impact_cases_" + suffix, "impact_versions_" + suffix
    for settings in (p.admin_settings, p.settings):
        settings.database.postgres_test_case_table = cases
        settings.database.postgres_test_case_version_table = versions
    original = PostgresDocumentImpactStore(p.admin_settings)
    await original.initialize()
    p.settings.database.postgres_preinitialized_components.append("document_impact")
    try:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            # No case bodies are selected in this schema fixture. These two
            # relations support the original empty-ANY scope validation query.
            cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY,project_id UUID NOT NULL)").format(sql.Identifier(cases)))
            cur.execute(sql.SQL("CREATE TABLE {} (id UUID PRIMARY KEY,case_id UUID NOT NULL,record JSONB NOT NULL)").format(sql.Identifier(versions)))
            for table in original.tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.base.p.role)))
            for table in (cases, versions):
                cur.execute(sql.SQL("GRANT SELECT,UPDATE(id) ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.base.p.role)))
        scope = p.seed.project_id
        config = DocumentImpactSettingsRecord(scope_key=scope, revision=1, payload=DocumentImpactPolicy())
        seed = DocumentImpactSourceSeed(project_id=scope, document_id=p.seed.document_id,
            version_id=p.seed.version_id, selection="explicit", config=config, difference_snapshot=diff, cases=[],
            batch_settings=DocumentImpactBatchSettings(scope_key=scope, revision=1, payload=DocumentImpactBatchPolicy()),
            invocation_snapshot=DocumentImpactInvocationSnapshot(config=DocumentImpactInvocationSettings(
                scope_key=scope, revision=1, payload=DocumentImpactInvocationPolicy()),
                tokenizer_version=None, runtime_parameters={}),
            response_protocol=capture_impact_response_protocol(version="impact-call-v5"),
            workflow_protocol=capture_impact_workflow_protocol(),
            reasoning_settings=DocumentImpactReasoningSettings(scope_key=scope, revision=1,
                payload=DocumentImpactReasoningPolicy()))
        payload = DocumentImpactInput(project_id=scope, document_id=seed.document_id, selection=seed.selection,
            config=config, difference_snapshot=diff, difference=p.result,
            old=p.views[0], new=p.views[1], cases=[], originals=[], source_links=[])
        envelope = DocumentImpactInputEnvelope(input_sha256=impact_record_hash(payload), input=payload)
        manifest = DocumentImpactBatches.build(seed, envelope)
        plan = DocumentImpactReasoningPlans.build(seed, envelope, manifest, impact_record_hash(manifest))
        yield SimpleNamespace(base=p.base, admin_settings=p.admin_settings, settings=p.settings,
            original=original, store=PostgresDocumentImpactStore(p.settings),
            tables=[*original.tables, cases, versions, *p.tables], seed=seed, envelope=envelope,
            manifest=manifest, plan=plan, stream="qa:test:impact-schema:" + suffix)
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in [*original.tables, versions, cases]:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


async def submit(p, key, *, store=None):
    request = DocumentImpactTaskRequest(creation_key=key, difference_snapshot_id=p.seed.difference_snapshot.id)
    return await (store or p.original).submit(p.seed, creation_key=key,
        request_hash=PostgresDocumentImpactStore.request_hash(request), stream=p.stream)


async def prepared(p, claim, *, store=None):
    store = store or p.original
    now = datetime.now(timezone.utc)
    input_ = DocumentImpactInputCheckpoint(task_id=claim.task.id, input_sha256=p.envelope.input_sha256,
        created_at=now, **object_metadata(p.envelope, claim.task.id + "/input"))
    manifest = DocumentImpactManifestCheckpoint(task_id=claim.task.id, input_sha256=input_.input_sha256,
        created_at=now, **object_metadata(p.manifest, claim.task.id + "/manifest"))
    plan = DocumentImpactReasoningCheckpoint(task_id=claim.task.id, input_sha256=input_.input_sha256,
        manifest_sha256=manifest.sha256, config_sha256=impact_record_hash(p.seed.reasoning_settings),
        created_at=now, **object_metadata(p.plan, claim.task.id + "/plan"))
    await store.save_input_checkpoint(claim, input_)
    await store.save_manifest_checkpoint(claim, manifest)
    await store.reasoning_plans.save(claim, plan)
    return input_, manifest, plan


def snapshot(p, claim, manifest):
    return DocumentImpactSnapshot(id=str(uuid4()), task_id=claim.task.id, seed=p.seed,
        input_sha256=p.envelope.input_sha256, manifest_sha256=manifest.sha256, status="partial",
        unit_count=len(DocumentImpactCallService.units(p.manifest)), analyzed_count=0, rule_count=0,
        created_at=datetime.now(timezone.utc),
        **object_metadata({"scope": "schema result metadata; no model inference"}, claim.task.id + "/result"))


async def call(p, claim, index):
    selection = DocumentImpactCallSelection(unit=DocumentImpactCallService.units(p.manifest)[index])
    # Only the ledger metadata is exercised; no model request is transmitted
    # and these byte counts are a fixture reservation, not provider usage.
    request = DocumentImpactCallObject(**object_metadata(selection, claim.task.id + f"/request-{index}"))
    budget = DocumentImpactTokenEstimate(method="utf8_bytes_estimate", encoding_name=None, tokenizer_version=None,
        content_tokens_or_estimate=1, framing_allowance_tokens=0, input_estimated_tokens=1,
        output_reserved_tokens=1, reserved_estimated_tokens=2, canonical_input_bytes=request.size_bytes)
    return await p.original.calls.prepare(claim, call_key="fixed-" + str(index),
        selection_hash=impact_record_hash(selection), selection=selection, request=request, budget=budget,
        manifest_sha256=impact_record_hash(p.manifest))


@pytest.mark.asyncio
async def test_impact_readiness_preserves_all_ledgers_and_runtime_owner_fencing(impact_login):
    p = impact_login
    queued = await submit(p, "original-queued")
    running = await submit(p, "original-running")
    old = await p.original.claim(p.seed.project_id, running.id, worker_id="same-worker")
    input_, manifest, plan = await prepared(p, old)
    response_call, inflight, ready = [await call(p, old, index) for index in range(3)]
    assert (await p.original.calls.start(old, response_call.id))[1]
    response = DocumentImpactCallObject(**object_metadata({"response": "schema-only"}, running.id + "/response"))
    response_call = await p.original.calls.save_response(old, response_call.id, response, "received")
    check = DocumentImpactResponseCheckpoint(task_id=running.id, call_id=response_call.id,
        request_sha256=response_call.request.sha256, response_sha256=response.sha256,
        manifest_sha256=manifest.sha256, result=DocumentImpactCallObject(**object_metadata(
            {"status": "ineligible", "reason": "fixture metadata only"}, running.id + "/assessment")),
        created_at=datetime.now(timezone.utc))
    await p.original.responses.save(old, check)
    assert (await p.original.calls.start(old, inflight.id))[1]
    completed = await submit(p, "original-completed")
    claim = await p.original.claim(p.seed.project_id, completed.id, worker_id="completed")
    _, final_manifest, _ = await prepared(p, claim)
    final = snapshot(p, claim, final_manifest)
    await p.original.save_snapshot_checkpoint(claim, final)
    completed = await p.original.finish(claim)
    failed = await submit(p, "original-failed")
    claim = await p.original.claim(p.seed.project_id, failed.id, worker_id="failed")
    failed = await p.original.finish_failed(claim, error_code="fixture_unavailable", message="original schema fixture")
    originals = await p.original.list_tasks(p.seed.project_id, p.seed.document_id)
    assert {task.status for task in originals.items} == {"queued", "running", "completed", "failed"}
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_task", (p.original._tasks,))
        assert not any(cur.fetchone().values())
    before = physical_parse(p)
    await p.store.initialize()
    await p.store.initialize()
    assert physical_parse(p) == before
    assert await p.store.list_tasks(p.seed.project_id, p.seed.document_id) == originals
    assert await p.store.reasoning_plans.get(p.seed.project_id, p.seed.document_id, running.id) == plan
    assert await p.store.responses.get(p.seed.project_id, p.seed.document_id, running.id, response_call.id) == check
    assert (await submit(p, "original-queued", store=p.store)).id == queued.id
    for task in (completed, failed):
        assert await p.store.claim(p.seed.project_id, task.id, worker_id="terminal") is None
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s").format(
            sql.Identifier(p.original._tasks)), (running.id,))
    resumed = await p.store.claim(p.seed.project_id, running.id, worker_id="same-worker")
    assert resumed.seed == p.seed and resumed.task.input_checkpoint == input_
    assert resumed.task.phase == "analyzing" and resumed.task.deadline_at == old.task.deadline_at
    assert resumed.attempt_id != old.attempt_id and resumed.lease_token != old.lease_token
    before_stale = physical_parse(p)
    for operation in (p.store.heartbeat(old), p.store.save_input_checkpoint(old, input_),
        p.store.save_manifest_checkpoint(old, manifest), p.store.reasoning_plans.save(old, plan),
        p.store.responses.save(old, check), p.store.calls.start(old, ready.id), p.store.finish_failed(
            old, error_code="stale", message="stale fixture")):
        with pytest.raises(ContinuationLeaseLostError):
            await operation
    assert physical_parse(p) == before_stale
    assert await p.store.get_manifest_checkpoint(p.seed.project_id, p.seed.document_id, running.id) == manifest
    assert not (await p.store.calls.start(resumed, response_call.id))[1]
    unknown = await p.store.calls.mark_unknown(resumed, inflight.id, code="recovered_without_response")
    assert unknown.phase == "outcome_unknown" and not (await p.store.calls.start(resumed, inflight.id))[1]
    assert (await p.store.calls.start(resumed, ready.id))[1]
    await p.store.calls.mark_unknown(resumed, ready.id, code="fixture_no_transmission")
    assert await p.store.reasoning_plans.save(resumed, plan) == plan
    assert await p.store.responses.save(resumed, check) == check
    assert (await p.store.finish_failed(resumed, error_code="fixture_unresolved", message="no model sent")).input_checkpoint == input_
    assert (await submit(p, "runtime-new", store=p.store)).status == "queued"
    after = physical_parse(p)
    await p.store.initialize()
    assert physical_parse(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    ("task", "input_checkpoint"), ("task", "difference_snapshot_id"),
    *((relation, damage) for relation in ("manifest", "calls", "responses", "plans")
        for damage in ("missing", "record", "key")),
    ("calls", "scope_key"),
])
async def test_impact_schema_contract_covers_original_auxiliary_relations(impact_login, relation, damage):
    p = impact_login
    table = {"task": p.original._tasks, "manifest": p.original._manifests, "calls": p.original.calls.table,
        "responses": p.original.responses.table, "plans": p.original.reasoning_plans.table}[relation]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if damage == "missing":
            # Only this fixture's fresh empty dependent relations are removed.
            if relation in {"manifest", "calls"}:
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original.responses.table)))
            if relation == "manifest":
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original.calls.table)))
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage in {"key", "scope_key"}:
            if relation in {"manifest", "calls"} and damage == "key":
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original.responses.table)))
            if relation == "manifest" and damage == "key":
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original.calls.table)))
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype=%s",
                (table, "p" if damage == "key" else "u"))
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(
                sql.Identifier(table), sql.Identifier(cur.fetchone()["conname"])))
        else:
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(damage)))
    before = physical_parse(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_parse(p) == before


@pytest.mark.asyncio
async def test_runtime_impact_manifest_and_phase_remain_atomic(impact_login):
    p = impact_login
    await p.store.initialize()
    task = await submit(p, "manifest-rollback", store=p.store)
    claim = await p.store.claim(p.seed.project_id, task.id, worker_id="runtime")
    input_ = DocumentImpactInputCheckpoint(task_id=task.id, input_sha256=p.envelope.input_sha256,
        created_at=datetime.now(timezone.utc), **object_metadata(p.envelope, task.id + "/input"))
    manifest = DocumentImpactManifestCheckpoint(task_id=task.id, input_sha256=input_.input_sha256,
        created_at=input_.created_at, **object_metadata(p.manifest, task.id + "/manifest"))
    await p.store.save_input_checkpoint(claim, input_)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_impact_phase CHECK(phase<>'analyzing')").format(
            sql.Identifier(p.original._tasks)))
    before = physical_parse(p)
    with pytest.raises(IntegrityError, match="reject_impact_phase"):
        await p.store.save_manifest_checkpoint(claim, manifest)
    assert physical_parse(p) == before
    assert await p.store.get_manifest_checkpoint(p.seed.project_id, p.seed.document_id, task.id) is None
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT reject_impact_phase").format(sql.Identifier(p.original._tasks)))
    assert await p.store.save_manifest_checkpoint(claim, manifest) == manifest


def test_document_impact_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["document_impact"])
    assert config.postgres_preinitialized_components == ["document_impact"]
