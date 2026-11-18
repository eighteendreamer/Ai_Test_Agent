"""Original encrypted references keep ownership under a real DML-only login."""
from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import secrets
from types import SimpleNamespace
from uuid import uuid4

from cryptography.fernet import Fernet
from psycopg import sql
import pytest
import pytest_asyncio

from src.core.config import DatabaseConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.modes.api_testing_mode.campaign_state import CredentialSession
from src.modes.api_testing_mode.credential_reference_service import ApiCredentialReferenceService
from src.runtime.postgres_api_credential_store import ApiCredentialReferenceError, PostgresApiCredentialStore
from tests.test_session_schema_lifecycle import (
    session_login, project_login, restricted_checkpoint_login, checkpoint_harness, harness,
    backup_databases, postgres_commands,
)
from tests.test_runtime_schema_inventory_production import _postgres_schema


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


@pytest_asyncio.fixture
async def credential_login(session_login):
    p = session_login
    admin = p.admin.model_copy(deep=True)
    admin.database.channel_credential_encryption_key = Fernet.generate_key().decode()
    runtime = p.settings.model_copy(deep=True)
    runtime.database.channel_credential_encryption_key = admin.database.channel_credential_encryption_key
    runtime.database.postgres_preinitialized_components = ["projects", "sessions", "api_credential_references"]
    original = PostgresApiCredentialStore(admin)
    with postgres_connect(admin) as conn, conn.cursor() as cur:
        for table in original.tables:
            cur.execute("SELECT to_regclass(%s) AS relation", (table,))
            assert cur.fetchone()["relation"] is None
    await original.initialize()
    refs = ApiCredentialReferenceService(store=original, session_store=p.original)
    parent = await p.original.get_session(p.session_id)
    turn, task_id, child_id, job_id = (str(uuid4()) for _ in range(4))
    child = replace(parent, id=child_id, title="Original dispatch child", messages=[],
        event_count=0, snapshot_count=0, state_revision=0,
        metadata={"parent_session_id": parent.id, "parent_turn_id": turn,
            "task_id": task_id, "dispatch_role": "api_execution_worker"})
    parent.metadata.setdefault("worker_dispatches", []).append({
        "child_session_id": child.id, "parent_turn_id": turn, "task_id": task_id})
    await p.original.save_session(parent)
    await p.original.save_session(child)
    credential = CredentialSession(credential_session_id=str(uuid4()), auth_type="bearer",
        token=secrets.token_hex(24), source="test_owned")
    parent_context = {"session_id": parent.id, "turn_id": turn}
    dispatch_ref = await refs.freeze_dispatch(parent_context=parent_context, dispatch_task_id=task_id,
        task={"task_id": task_id, "auth_ref": credential.credential_session_id,
            "method": "GET", "path": "/retained", "input": {"zero": 0, "flag": False, "empty": None}},
        token_field="token", credential=credential)
    context = SimpleNamespace(session_id=child.id, tool_job_id=job_id)
    result = {"status": "completed", "response_body": {"zero": 0, "flag": False, "empty": None}}
    result_ref = await refs.save_worker_result(dispatch_ref=dispatch_ref, context=context, result=result)
    store = PostgresApiCredentialStore(runtime)
    try:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in original.tables:
                # Append-only references need no SQL UPDATE/DELETE privileges.
                cur.execute(sql.SQL("GRANT SELECT,INSERT ON {} TO {}").format(
                    sql.Identifier(table), sql.Identifier(p.h.p.role)))
        yield SimpleNamespace(p=p, admin=admin, settings=runtime, original=original, store=store,
            service=ApiCredentialReferenceService(store=store, session_store=p.store), parent=parent,
            child=child, parent_context=parent_context, credential=credential, context=context,
            dispatch_ref=dispatch_ref, result_ref=result_ref, result=result,
            job=SimpleNamespace(id=job_id, session_id=child.id))
    finally:
        with postgres_connect(admin) as conn, conn.cursor() as cur:
            for table in original.tables:
                cur.execute("SELECT to_regclass(%s) AS relation", (table,))
                if cur.fetchone()["relation"] is not None:
                    cur.execute(sql.SQL("REVOKE ALL ON {} FROM {}").format(
                        sql.Identifier(table), sql.Identifier(p.h.p.role)))


def physical_references(h):
    schema = _postgres_schema(h.admin)["tables"]
    records = {}
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        for table in h.original.tables:
            cur.execute("SELECT to_regclass(%s)::oid AS oid", (table,))
            oid = cur.fetchone()["oid"]
            rows = []
            if oid is not None:
                cur.execute(sql.SQL("SELECT row_to_json(t)::text AS value FROM {} t ORDER BY 1").format(sql.Identifier(table)))
                rows = [row["value"] for row in cur.fetchall()]
            records[table] = (oid, schema.get(table), digest(rows))
    return records


@pytest.mark.asyncio
async def test_preinitialized_private_service_preserves_ciphertext_and_original_reference_chain(credential_login):
    h = credential_login
    before = physical_references(h)
    await h.service.initialize()
    await h.service.initialize()
    assert physical_references(h) == before
    payload, credential, parent = await h.service.resolve_dispatch(h.dispatch_ref, h.context)
    assert parent.id == h.parent.id
    assert payload["task"]["input"] == {"zero": 0, "flag": False, "empty": None}
    assert digest(credential.model_dump(mode="json")) == digest(h.credential.model_dump(mode="json"))
    assert await h.service.load_worker_result(h.result_ref, dispatch_ref=h.dispatch_ref, job=h.job,
        session=h.child, parent_context=h.parent_context) == h.result
    await h.service.save_parent_credential(h.credential, h.parent_context)
    repeated = await h.service.freeze_dispatch(parent_context=h.parent_context,
        dispatch_task_id=payload["dispatch_task_id"], task=payload["task"],
        token_field=payload["auth_token_field"], credential=None)
    assert repeated == h.dispatch_ref
    assert await h.service.save_worker_result(dispatch_ref=h.dispatch_ref, context=h.context, result=h.result) == h.result_ref
    assert physical_references(h) == before, "An idempotent append rewrote original ciphertext"
    with pytest.raises(ApiCredentialReferenceError, match="identity_conflict"):
        await h.service.save_worker_result(dispatch_ref=h.dispatch_ref, context=h.context,
            result={**h.result, "status": "different"})
    assert physical_references(h) == before
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        for table in h.original.tables:
            cur.execute(sql.SQL("SELECT ciphertext FROM {}").format(sql.Identifier(table)))
            # Never print generated private sample values, even on assertion failure.
            private_absent = all(h.credential.token not in row["ciphertext"] for row in cur.fetchall())
            assert private_absent


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,damage", [
    (kind, damage) for kind in ("credentials", "dispatches", "results") for damage in ("missing", "column", "key")
])
async def test_private_reference_missing_contract_is_not_repaired(credential_login, kind, damage):
    h = credential_login
    table = getattr(h.original, "_" + kind)
    with postgres_connect(h.admin) as conn, conn.cursor() as cur:
        if damage == "missing":
            cur.execute(sql.SQL("DROP TABLE {}").format(sql.Identifier(table)))
        elif damage == "column":
            cur.execute(sql.SQL("ALTER TABLE {} DROP COLUMN content_sha256").format(sql.Identifier(table)))
        else:
            cur.execute("SELECT conname FROM pg_constraint WHERE conrelid=to_regclass(%s) AND contype='p'", (table,))
            name = cur.fetchone()["conname"]
            cur.execute(sql.SQL("ALTER TABLE {} DROP CONSTRAINT {}").format(sql.Identifier(table), sql.Identifier(name)))
    before = physical_references(h)
    with pytest.raises(ValueError, match="preinitialized"):
        await h.service.initialize()
    assert physical_references(h) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["missing", "different"])
async def test_private_readiness_does_not_claim_key_or_rewrite_old_ciphertext(credential_login, key):
    h = credential_login
    runtime = h.settings.model_copy(deep=True)
    runtime.database.channel_credential_encryption_key = "" if key == "missing" else Fernet.generate_key().decode()
    service = ApiCredentialReferenceService(store=PostgresApiCredentialStore(runtime), session_store=h.p.store)
    before = physical_references(h)
    await service.initialize()
    reason = "key_unavailable" if key == "missing" else "decryption_failed"
    with pytest.raises(ApiCredentialReferenceError, match=reason):
        await service.resolve_dispatch(h.dispatch_ref, h.context)
    assert physical_references(h) == before


@pytest.mark.asyncio
async def test_private_reference_runtime_keeps_owner_scope_boundary(credential_login):
    h = credential_login
    await h.service.initialize()
    before = physical_references(h)
    with pytest.raises(ApiCredentialReferenceError, match="reference_unavailable"):
        await h.store.load_credential(h.credential.credential_session_id,
            owner_session_id=h.child.id, project_id=h.parent.project_id)
    with pytest.raises(ApiCredentialReferenceError, match="result_scope_invalid"):
        await h.service.load_worker_result(h.result_ref, dispatch_ref=h.dispatch_ref, job=h.job,
            session=h.child, parent_context={**h.parent_context, "session_id": h.child.id})
    assert physical_references(h) == before


def test_private_reference_component_is_explicitly_configurable():
    config = DatabaseConfig(redis_url="redis://127.0.0.1:1/0",
        postgres_preinitialized_components=["sessions", "api_credential_references"])
    assert config.postgres_preinitialized_components[-1] == "api_credential_references"
