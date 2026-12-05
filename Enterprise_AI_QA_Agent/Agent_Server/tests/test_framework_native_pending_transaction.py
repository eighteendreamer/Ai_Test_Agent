"""Admission rechecks native originals on the caller's connection, without writes."""
import asyncio
import json
from copy import deepcopy

import pytest
from langgraph.checkpoint.postgres import PostgresSaver
from psycopg.rows import dict_row

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_message_pending_reader import read_pending_message
from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired
from tests.framework_pending_message_fixture import (
    harness, checkpoint_harness, projection_harness, root_budget_provider, ordinary_pending_message,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_pending_original_recheck_uses_same_transaction_and_preserves_search_path(ordinary_pending_message, monkeypatch, tmp_path):
    from src.application.deep_agents.native_pending import read_native_pending_original
    from src.application.runtime import framework_native_schema

    h = ordinary_pending_message
    adapter = h.runtime._deep_agent_bound_runtime_adapter
    candidate = await read_pending_message(h.tasks, h.binding, h.owner.id, native_reader=adapter.open_native_reader)
    backend_pids = []
    build = framework_native_schema.native_graph_schema
    def observed(*args, **kwargs):
        with kwargs["saver"].conn.cursor(row_factory=dict_row) as raw:
            raw.execute("SELECT pg_backend_pid() AS pid")
            backend_pids.append(raw.fetchone()["pid"])
        return build(*args, **kwargs)
    def forbidden(*args, **kwargs):
        pytest.fail("Source-only transaction recheck performed deployment setup")
    monkeypatch.setattr(framework_native_schema, "native_graph_schema", observed)
    monkeypatch.setattr(PostgresSaver, "setup", forbidden)

    def verify():
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            cur.execute("SELECT pg_backend_pid() AS pid,current_setting('search_path') AS path")
            before = cur.fetchone()
            restored = read_native_pending_original(cur, h.settings, candidate.source,
                candidate.native_read.proof, candidate.graph_input_asset)
            assert restored == candidate.native_read
            assert backend_pids == [before["pid"]]
            cur.execute("SELECT pg_backend_pid() AS pid,current_setting('search_path') AS path")
            assert cur.fetchone() == before
            rejected = []
            for key, value in {"checkpoint_id": "historical", "checkpoint_sha256": "a" * 64,
                "snapshot_sha256": "a" * 64, "pending_writes_sha256": "a" * 64,
                "binding_fingerprint": "a" * 64, "thread_id": "foreign", "checkpoint_namespace": "child",
                "task_count": 99, "pending_write_count": 99, "next_nodes": ["model"], "serializer": "future",
                "schema_version": 99, "scope": "execution", "execution_authority": True}.items():
                raw = candidate.native_read.proof.model_dump(mode="json")
                raw[key] = value
                with pytest.raises((FrameworkMessageStageRecoveryRequired, ValueError)):
                    read_native_pending_original(cur, h.settings, candidate.source, raw, candidate.graph_input_asset)
                cur.execute("SELECT pg_backend_pid() AS pid,current_setting('search_path') AS path")
                assert cur.fetchone() == before
                rejected.append(key)
            return before["pid"], rejected
    pid, rejected = await asyncio.to_thread(verify)
    assert len(rejected) == 14
    assert await h.tasks.get(h.owner.id) == h.expired
    assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == h.pending_original_jobs
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
    (tmp_path / "same-connection-pending.json").write_text(json.dumps({"backend_pid": pid,
        "same_connection": True, "search_path_restored": True, "negative_proofs": rejected,
        "model_requests": 1, "effects": 2, "execution_authority": False}, indent=2), encoding="utf-8")


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
async def test_message_pending_reader_rechecks_native_writes_after_io_disposal(ordinary_pending_message):
    from contextlib import asynccontextmanager
    from psycopg import sql

    h = ordinary_pending_message
    adapter = h.runtime._deep_agent_bound_runtime_adapter
    stage = h.pending_stages.get(h.owner.id, h.session_id)
    changed_rows = []

    @asynccontextmanager
    async def read_then_change(*args, **kwargs):
        async with adapter.open_native_reader(*args, **kwargs) as opened:
            snapshot = await opened[0].aget_state({"configurable": {"thread_id": h.binding.thread_id}}, subgraphs=True)
            checkpoint_id = snapshot.config["configurable"]["checkpoint_id"]
            yield opened
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            table = sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoint_writes").as_string()
            cur.execute(f"UPDATE {table} SET channel='__error__' WHERE thread_id=%s AND checkpoint_ns=%s "
                "AND checkpoint_id=%s AND channel='messages'",
                (h.binding.thread_id, h.binding.checkpoint_namespace, checkpoint_id))
            assert cur.rowcount == 1
            cur.execute(f"SELECT * FROM {table} WHERE thread_id=%s ORDER BY checkpoint_id,task_id,idx", (h.binding.thread_id,))
            changed_rows.extend(deepcopy(cur.fetchall()))

    with pytest.raises(FrameworkMessageStageRecoveryRequired):
        await read_pending_message(h.tasks, h.binding, h.owner.id, native_reader=read_then_change)
    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        table = sql.Identifier(h.settings.deep_agents.checkpoint_schema, "checkpoint_writes").as_string()
        cur.execute(f"SELECT * FROM {table} WHERE thread_id=%s ORDER BY checkpoint_id,task_id,idx", (h.binding.thread_id,))
        assert cur.fetchall() == changed_rows
    assert h.pending_stages.get(h.owner.id, h.session_id) == stage
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects


@pytest.mark.asyncio
@pytest.mark.parametrize("root_budget_provider", ["openai_chat_completions"], indirect=True)
@pytest.mark.parametrize("changed", ["pending_write", "metadata", "new_head"])
async def test_transaction_recheck_rejects_actual_native_drift_without_repair(ordinary_pending_message, changed):
    from psycopg import sql
    from langgraph.checkpoint.base import empty_checkpoint
    from src.application.deep_agents.native_pending import read_native_pending_original

    h = ordinary_pending_message
    candidate = await read_pending_message(h.tasks, h.binding, h.owner.id,
        native_reader=h.runtime._deep_agent_bound_runtime_adapter.open_native_reader)
    proof = candidate.native_read.proof
    def verify():
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            table = sql.Identifier(h.settings.deep_agents.checkpoint_schema,
                "checkpoint_writes" if changed == "pending_write" else "checkpoints").as_string()
            parameters = (h.binding.thread_id, h.binding.checkpoint_namespace, proof.checkpoint_id)
            if changed == "pending_write":
                cur.execute(f"UPDATE {table} SET channel='__error__' WHERE thread_id=%s AND checkpoint_ns=%s "
                    "AND checkpoint_id=%s AND channel='messages'", parameters)
            elif changed == "metadata":
                cur.execute(f"UPDATE {table} SET metadata=metadata || '{{\"test_read_drift\":true}}'::jsonb "
                    "WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s", parameters)
            else:
                new_id = empty_checkpoint()["id"]
                assert new_id > proof.checkpoint_id
                cur.execute(f"INSERT INTO {table}(thread_id,checkpoint_ns,checkpoint_id,parent_checkpoint_id,type,checkpoint,metadata) "
                    "SELECT thread_id,checkpoint_ns,%s,checkpoint_id,type,jsonb_set(checkpoint,'{id}',%s::jsonb),metadata "
                    "FROM " + table + " WHERE thread_id=%s AND checkpoint_ns=%s AND checkpoint_id=%s",
                    (new_id, json.dumps(new_id), *parameters))
            assert cur.rowcount == 1
            cur.execute(f"SELECT * FROM {table} WHERE thread_id=%s AND checkpoint_ns=%s ORDER BY checkpoint_id",
                parameters[:2])
            changed_rows = deepcopy(cur.fetchall())
            # The uncommitted own change must be visible to the SDK. A second
            # connection would miss it and incorrectly accept the old proof.
            with pytest.raises(FrameworkMessageStageRecoveryRequired):
                read_native_pending_original(cur, h.settings, candidate.source, proof, candidate.graph_input_asset)
            cur.execute(f"SELECT * FROM {table} WHERE thread_id=%s AND checkpoint_ns=%s ORDER BY checkpoint_id",
                parameters[:2])
            assert cur.fetchall() == changed_rows
    await asyncio.to_thread(verify)
    assert len(h.pending_requests) == 1 and h.effects == h.pending_original_effects
    assert await h.tasks.get(h.owner.id) == h.expired
    assert [job.model_dump(mode="json") for job in await h.jobs.list_jobs(h.session_id)] == h.pending_original_jobs
