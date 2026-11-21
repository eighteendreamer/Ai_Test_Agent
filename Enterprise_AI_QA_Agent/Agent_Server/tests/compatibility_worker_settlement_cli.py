"""Use the existing SQL gate and original CLIs, never a replacement settler."""
import hashlib
import json

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from tests.test_code_review_execution_cli import (
    kill_review_at_gate, review_sql_gate, wait_review_expiry, wait_review_gate,
)


def terminal_material(settings, run_item_id):
    with postgres_connect(settings) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cursor.execute(f"SELECT record FROM {settings.database.postgres_test_run_attempt_table} WHERE run_item_id=%s",
            (run_item_id,))
        record, = [row["record"] for row in cursor.fetchall()]
        material = {"checkpoint": record["checkpoint_payload"]}
        tables = [settings.database.postgres_snapshot_table, settings.database.postgres_tool_job_table,
            settings.database.postgres_tool_artifact_table, settings.database.postgres_agent_task_table + "_model_call"]
        tables.extend(settings.deep_agents.checkpoint_schema + "." + name for name in (
            "checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"))
        for table in tables:
            cursor.execute(f"SELECT to_jsonb(t) AS row FROM {table} t ORDER BY to_jsonb(t)::text")
            material[table] = [row["row"] for row in cursor.fetchall()]
        return material


def producer_identity(settings, binding, task_id):
    with postgres_connect(settings) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        material = []
        for table, column, identity in (
            (settings.database.postgres_agent_task_table, "id", task_id),
            (settings.database.postgres_agent_attempt_table, "task_id", task_id),
            (settings.database.postgres_agent_task_table + "_runtime", "binding_id", binding.binding_id),
        ):
            cursor.execute(f"SELECT to_jsonb(t) AS row FROM {table} t WHERE {column}=%s ORDER BY to_jsonb(t)::text",
                (identity,))
            row, = [entry["row"] for entry in cursor.fetchall()]
            material.append(row)
        return hashlib.sha256(json.dumps(material, sort_keys=True).encode()).hexdigest()


async def kill_query_before_settlement(*, settings, processes, binding, run_item_id,
        run_id, start_worker, worker, queue, get, observations, tmp_path, pids):
    # Same durable Assessment -> formal transaction boundary as the Smoke CLI
    # test; SQL still returns NEW unchanged and the original CLI owns recovery.
    async with review_sql_gate(settings, settings.database.postgres_event_table,
            "INSERT", "NEW.type='test_run.case_settled'") as blocker:
        child = start_worker("compat-query-killed")
        pids.append(child.pid)
        observed = await wait_review_gate(settings, child, blocker, timeout_seconds=240)
        retained = terminal_material(settings, run_item_id)
        checkpoint = retained["checkpoint"]
        assert checkpoint["schema_version"] == 12
        assert checkpoint["assessment"]["completion"]["status"] == "failed"
        original_task_id = checkpoint["runtime_result_asset"]["task_id"]
        before = observations()
        assert before["model_requests"] == 4 and before["graph_requests"] == 3
        assert before["target_requests"] == ["/reviewed"]
        run = await get("/runs/" + run_id)
        assert run["run"]["status"] == "running" and run["results"] == []
        evidence = {"scope": "original compatibility Assessment; formal settlement rolled back",
            "worker_pid": child.pid, "blocked_backend": dict(observed),
            "origin_task_id": original_task_id, "originals": retained, "observations": before}
        (tmp_path / "compatibility-settlement-before-loss.json").write_text(
            json.dumps(evidence, indent=2), encoding="utf-8")
        await kill_review_at_gate(settings, processes, child, observed, blocker)
    assert terminal_material(settings, run_item_id) == retained and observations() == before
    await wait_review_expiry(settings, binding.session_id)
    await worker("compat-recovery-admission")
    with postgres_connect(settings) as connection, connection.cursor() as cursor:
        cursor.execute("SET TRANSACTION READ ONLY")
        cursor.execute(f"SELECT id,status,attempt_no,parent_task_id FROM {settings.database.postgres_agent_task_table} "
            "WHERE operation='case_settle' AND run_item_id=%s", (run_item_id,))
        successor, = [dict(row) for row in cursor.fetchall()]
        assert successor["status"] == "queued" and successor["attempt_no"] == 0
        assert successor["parent_task_id"] == original_task_id
        cursor.execute(f"SELECT status,attempt_no,error_code FROM {settings.database.postgres_agent_task_table} WHERE id=%s",
            (original_task_id,))
        assert dict(cursor.fetchone()) == {"status": "recovery_required", "attempt_no": 1,
            "error_code": "execution_owner_expired"}
    identity = producer_identity(settings, binding, original_task_id)
    assert terminal_material(settings, run_item_id) == retained and observations() == before
    assert await PostgresTaskOutbox(settings).relay_once(queue, limit=1) == 1
    await worker("compat-recovery-settlement")
    assert producer_identity(settings, binding, original_task_id) == identity
    assert terminal_material(settings, run_item_id) == retained and observations() == before
    evidence.update(successor=successor, producer_identity=identity)
    return evidence
