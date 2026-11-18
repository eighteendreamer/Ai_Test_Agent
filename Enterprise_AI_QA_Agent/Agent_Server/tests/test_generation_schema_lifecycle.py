"""Prepared generation groups retain module responses, receipts and retry lineage."""
from __future__ import annotations

import hashlib
from types import SimpleNamespace
from uuid import uuid4

from psycopg import sql
import pytest
import pytest_asyncio
from sqlalchemy.exc import IntegrityError

from src.application.test_cases.case_store import PostgresTestCaseStore
from src.application.test_cases.document_generation_sources import document_segments
from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_generation_task_store import PostgresGenerationTaskStore
from src.runtime.store import ContinuationLeaseLostError
from src.schemas.case_generation import (
    CaseGenerationAuthoringSnapshot, PreparedCaseGeneration, IncrementalGenerationModule,
    fixed_generation_snapshot, generation_hash,
)
from src.schemas.case_generation_tasks import GenerationTaskSettings, GenerationTaskPolicy
from src.schemas.case_management import GenerationTemplatePayload, GenerationTemplateRecord, TestCaseGenerateRequest as GenerateRequest
from src.schemas.document_case_generation import DocumentGenerationRequest, DocumentGenerationScope
from src.schemas.generation_receipts import GenerationObject
from src.schemas.model_config import ModelInvocationRequest
from src.schemas.skill_snapshot import SkillPromptSnapshot
from tests.test_case_schema_lifecycle import captured_draft
from tests.test_document_parse_schema_lifecycle import (
    parse_login, document_login, document_version, physical_parse,
    submit as parse_submit, snapshot as parse_snapshot,
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)


def metadata(value, name):
    raw = value.model_dump_json().encode("utf-8")
    return GenerationObject(storage_uri="fixture://generation-metadata-only/" + name,
        sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw))


@pytest_asyncio.fixture
async def generation_login(parse_login):
    p = parse_login
    task = await parse_submit(p, "generation-original-parse")
    claim = await p.original.claim(p.seed.project_id, task.id, worker_id="original-parser")
    parsed = parse_snapshot(p, claim)
    await p.original.save_snapshot_checkpoint(claim, parsed)
    await p.original.finish(claim)
    suffix = uuid4().hex[:16]
    for settings in (p.admin_settings, p.settings):
        settings.database.postgres_test_case_table = "gen_cases_" + suffix
        settings.database.postgres_test_case_version_table = "gen_versions_" + suffix
    cases = PostgresTestCaseStore(p.admin_settings)
    await cases.initialize()
    original = PostgresGenerationTaskStore(p.admin_settings, cases)
    await original.initialize()
    p.settings.database.postgres_preinitialized_components += ["test_cases", "document_case_gen"]
    tables = [*original.tables, cases._version_table, cases._case_table]
    try:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("GRANT SELECT,INSERT,UPDATE ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.base.p.role)))
        prompt = "Schema fixture prompt snapshot; no generation model is invoked."
        authoring = fixed_generation_snapshot(CaseGenerationAuthoringSnapshot, model_key="schema-model",
            model_parameters={"key": "schema-model"}, runtime_parameters={}, transport_options=None,
            skills=[SkillPromptSnapshot(key="schema-skill", prompt_block=prompt,
                sha256=hashlib.sha256(prompt.encode()).hexdigest())])
        template = GenerationTemplatePayload(name="Schema template", writing_guidance=prompt,
            example_json={"steps": [{"action": "fixture"}]})
        template = GenerationTemplateRecord(project_id=p.seed.project_id, scope_key=p.seed.project_id,
            revision=1, is_default=False, content_hash=generation_hash(template.model_dump(mode="json")), payload=template)
        segments = document_segments(p.result)
        modules = []
        for segment in segments:
            prepared = fixed_generation_snapshot(PreparedCaseGeneration, authoring=authoring,
                request=GenerateRequest(objective="Schema fixture", mode_key="api_testing", model_key=authoring.model_key),
                invocation=ModelInvocationRequest(system_prompt=prompt,
                    messages=[{"role": "user", "content": p.result.text}]),
                prompt_version="schema-v1", requires_content_json=True)
            modules.append(fixed_generation_snapshot(IncrementalGenerationModule, id=segment.module_id,
                kind="create", target=None, expected_latest_version=None, generation=prepared))
        scope = fixed_generation_snapshot(DocumentGenerationScope, project_id=p.seed.project_id,
            document_id=p.seed.document_id, request=DocumentGenerationRequest(parse_snapshot_id=parsed.id,
                objective="Schema fixture", mode_key="api_testing"), parse_snapshot=parsed, text=p.result.text,
            segments=segments, template=template, authoring=authoring, modules=modules,
            basis_limitations=["schema metadata only; no model quality claim"])
        config = GenerationTaskSettings(scope_key=p.seed.project_id, revision=1, payload=GenerationTaskPolicy())
        yield SimpleNamespace(base=p.base, admin_settings=p.admin_settings, settings=p.settings,
            original=original, store=PostgresGenerationTaskStore(p.settings, PostgresTestCaseStore(p.settings)),
            tables=[*tables, *p.tables], scope=scope, config=config, cases=cases,
            stream="qa:test:generation-schema:" + suffix)
    finally:
        with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
            for table in tables:
                cur.execute(sql.SQL("DROP TABLE IF EXISTS {}").format(sql.Identifier(table)))


async def submit(p, key, *, store=None):
    return await (store or p.original).submit_group(p.scope, metadata(p.scope, "scope"), p.config,
        creation_key=key, request_hash=generation_hash({"scope": p.scope.sha256, "key": key}), stream=p.stream)


async def claimed(p, key, *, store=None):
    target = store or p.original
    group = await submit(p, key, store=target)
    task = (await target.list_modules(p.scope.project_id, group.id))[0]
    claim = await target.claim(p.scope.project_id, task.id, worker_id="schema-worker")
    return group, task, claim


async def response(p, claim, *, store=None):
    target = store or p.original
    await target.begin_invocation(claim, {"scope": "schema-only; no transmitted request"})
    saved = metadata(p.scope.modules[0].generation.invocation, claim.task.id + "/response")
    await target.save_response(claim, saved)
    return saved


def draft(p, key):
    return captured_draft(SimpleNamespace(original=p.cases, projects=[p.scope.project_id]), key=key)


@pytest.mark.asyncio
async def test_generation_readiness_preserves_groups_responses_receipts_and_retry_lineage(generation_login):
    p = generation_login
    queued = await submit(p, "original-queued")
    running_group, running, old = await claimed(p, "original-response")
    saved = await response(p, old)
    _, completed, claim = await claimed(p, "original-completed")
    await response(p, claim)
    completed = await p.original.commit_module(claim, p.scope.modules[0], [draft(p, "original-generated")],
        scope_sha256=p.scope.sha256)
    parent_group, failed, claim = await claimed(p, "original-failed")
    failed_response = await response(p, claim)
    failed = await p.original.finish_failed(claim, error_code="draft_commit_rejected", message="schema fixture")
    retry = await p.original.submit_retry(failed, parent_group, p.scope.modules[0], p.config,
        creation_key="original-retry", stream=p.stream)
    assert retry.strategy == "saved_response" and retry.response == failed_response
    originals = await p.original.list_tasks(p.scope.project_id, p.scope.document_id)
    assert {task.status for task in originals.items} == {"queued", "running", "completed", "failed"}
    with postgres_connect(p.settings) as conn, conn.cursor() as cur:
        cur.execute("SELECT has_schema_privilege(current_user,'public','CREATE') AS create_schema,"
            "has_table_privilege(current_user,%s,'DELETE') AS delete_task", (p.original._tasks,))
        assert not any(cur.fetchone().values())
    before = physical_parse(p)
    await p.store.initialize()
    await p.store.initialize()
    assert physical_parse(p) == before
    assert await p.store.list_tasks(p.scope.project_id, p.scope.document_id) == originals
    assert await p.store.get_group(p.scope.project_id, p.scope.document_id, group_id=running_group.id) == running_group
    assert await p.store.get_retry(p.scope.project_id, p.scope.document_id, retry_id=retry.id) == retry
    assert await submit(p, "original-queued", store=p.store) == queued
    assert await p.store.submit_retry(failed, parent_group, p.scope.modules[0], p.config,
        creation_key="original-retry", stream=p.stream) == retry
    for task in (completed, failed):
        assert await p.store.claim(p.scope.project_id, task.id, worker_id="terminal") is None
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("UPDATE {} SET lease_expires_at=clock_timestamp()-interval '1 second' WHERE id=%s").format(
            sql.Identifier(p.original._tasks)), (running.id,))
    resumed = await p.store.claim(p.scope.project_id, running.id, worker_id="schema-worker")
    assert resumed.seed == old.seed and resumed.task.checkpoint.response == saved
    assert resumed.task.deadline_at == old.task.deadline_at and resumed.task.phase == "response_saved"
    assert resumed.attempt_id != old.attempt_id and resumed.lease_token != old.lease_token
    before_stale = physical_parse(p)
    for operation in (p.store.heartbeat(old), p.store.save_response(old, saved),
        p.store.commit_module(old, p.scope.modules[0], [draft(p, "stale-draft")], scope_sha256=p.scope.sha256)):
        with pytest.raises(ContinuationLeaseLostError):
            await operation
    assert physical_parse(p) == before_stale
    recovered = await p.store.commit_module(resumed, p.scope.modules[0], [draft(p, "recovered-draft")],
        scope_sha256=p.scope.sha256)
    assert recovered.status == "completed" and recovered.checkpoint.receipt["response"] == saved.model_dump(mode="json")
    retry_claim = await p.store.claim(p.scope.project_id, retry.task_id, worker_id="retry-worker")
    assert retry_claim.seed.retry.id == retry.id and retry_claim.task.checkpoint.response == failed_response
    retry_result = await p.store.commit_module(retry_claim, p.scope.modules[0], [draft(p, "retry-draft")],
        scope_sha256=p.scope.sha256)
    assert retry_result.status == "completed" and await p.store.get(p.scope.project_id, failed.id) == failed
    assert (await submit(p, "runtime-new", store=p.store)).id != queued.id
    after = physical_parse(p)
    await p.store.initialize()
    assert physical_parse(p) == after


@pytest.mark.asyncio
@pytest.mark.parametrize("relation,damage", [
    *((relation, damage) for relation in ("group", "task", "retry") for damage in ("missing", "column", "key")),
    ("group", "scope_key"), ("task", "scope_key"), ("retry", "scope_key"), ("retry", "task_key"),
])
async def test_generation_schema_contract_is_checked_without_repair(generation_login, relation, damage):
    p = generation_login
    table = {"group": p.original._groups, "task": p.original._tasks, "retry": p.original._retries}[relation]
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        if relation in {"group", "task"} and damage in {"missing", "key"}:
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original._retries)))
            if relation == "group":
                cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(p.original._tasks)))
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage == "column":
            column = "seed" if relation == "task" else "record"
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN {}").format(sql.Identifier(table), sql.Identifier(column)))
        else:
            cur.execute("SELECT c.conname,ARRAY(SELECT a.attname FROM unnest(c.conkey) WITH ORDINALITY AS k(num,ord) "
                "JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.num ORDER BY k.ord) AS columns "
                "FROM pg_constraint c WHERE c.conrelid=to_regclass(%s) AND c.contype=%s",
                (table, "p" if damage == "key" else "u"))
            keys = cur.fetchall()
            expected = ("task_id",) if damage == "task_key" else ("project_id", "document_id", "creation_key")
            name = keys[0]["conname"] if damage == "key" else next(
                row["conname"] for row in keys if tuple(row["columns"]) == expected)
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
    before = physical_parse(p)
    with pytest.raises(ValueError, match="preinitialized"):
        await p.store.initialize()
    assert physical_parse(p) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["outbox", "draft"])
async def test_generation_runtime_transaction_boundaries_remain_atomic(generation_login, boundary):
    p = generation_login
    await p.store.initialize()
    if boundary == "draft":
        _, _, claim = await claimed(p, "runtime-draft-rollback", store=p.store)
        await response(p, claim, store=p.store)
    with postgres_connect(p.admin_settings) as conn, conn.cursor() as cur:
        table = p.original._outbox if boundary == "outbox" else p.original._tasks
        condition = sql.SQL("stream<>{}").format(sql.Literal(p.stream)) if boundary == "outbox" else sql.SQL("status<>'completed'")
        cur.execute(sql.SQL("ALTER TABLE {} ADD CONSTRAINT reject_generation_boundary CHECK({})").format(
            sql.Identifier(table), condition))
    before = physical_parse(p)
    with pytest.raises(IntegrityError, match="reject_generation_boundary"):
        if boundary == "outbox":
            await submit(p, "runtime-rejected", store=p.store)
        else:
            await p.store.commit_module(claim, p.scope.modules[0], [draft(p, "rolled-back-draft")],
                scope_sha256=p.scope.sha256)
    assert physical_parse(p) == before


def test_generation_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0", postgres_preinitialized_components=["document_case_gen"])
    assert config.postgres_preinitialized_components == ["document_case_gen"]
