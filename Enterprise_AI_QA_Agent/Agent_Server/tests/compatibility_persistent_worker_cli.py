"""Observe the real continuous CLI through two acknowledged original deliveries."""
import asyncio

from redis.asyncio import Redis

from src.infrastructure.postgres_runtime import postgres_connect
from tests.compatibility_worker_settlement_cli import terminal_material


async def persistent_query(*, settings, processes, start_worker, queue, get, run_id,
        run_item_id, pids):
    child = start_worker("compat-v2-query-persistent", persistent=True)
    pids.append(child.pid)
    probe = Redis.from_url(settings.database.redis_url, decode_responses=True)

    async def acknowledged():
        async with asyncio.timeout(120):
            while True:
                assert child.poll() is None, "Continuous query CLI exited; inspect its preserved stderr"
                group, = [row for row in await probe.xinfo_groups(queue.stream) if row["name"] == queue.group]
                stream = await probe.xinfo_stream(queue.stream)
                if not group["pending"] and group["last-delivered-id"] == stream["last-generated-id"]:
                    assert await probe.xlen(queue.stream + ":dead_letter") == 0
                    return {"last_delivered_id": group["last-delivered-id"],
                        "last_generated_id": stream["last-generated-id"], "pending": group["pending"]}
                await asyncio.sleep(.05)

    def task_rows():
        with postgres_connect(settings) as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            rows = {}
            for table in (settings.database.postgres_agent_task_table, settings.database.postgres_agent_attempt_table):
                cursor.execute(f"SELECT to_jsonb(t) AS row FROM {table} t ORDER BY to_jsonb(t)::text")
                rows[table] = [row["row"] for row in cursor.fetchall()]
            return rows

    try:
        first_ack = await acknowledged()
        first_run = await get("/runs/" + run_id)
        result, = first_run["results"]
        assert first_run["run"]["status"] == "completed" and result["status"] == "blocked"
        originals = terminal_material(settings, run_item_id)
        tasks = task_rows()
        with postgres_connect(settings) as connection, connection.cursor() as cursor:
            cursor.execute("SET TRANSACTION READ ONLY")
            cursor.execute(f"SELECT id,status,attempt_no FROM {settings.database.postgres_agent_task_table} "
                "WHERE run_item_id=%s ORDER BY sequence", (run_item_id,))
            history = [dict(row) for row in cursor.fetchall()]
            assert len(history) == 3
            assert all(row["status"] == "completed" and row["attempt_no"] == 1 for row in history)
            cursor.execute(f"SELECT payload FROM {settings.database.postgres_task_outbox_table} "
                "WHERE stream=%s AND payload->>'task_id'=%s", (queue.stream, history[-1]["id"]))
            payload, = [row["payload"] for row in cursor.fetchall()]
        replay_id = await queue.enqueue(payload)
        second_ack = await acknowledged()
        assert second_ack["last_generated_id"] == replay_id
        assert first_ack["last_generated_id"] != second_ack["last_generated_id"]
        assert await get("/runs/" + run_id) == first_run
        assert terminal_material(settings, run_item_id) == originals
        assert task_rows() == tasks
        assert child.poll() is None
        evidence = {"pid": child.pid, "command": child.args, "first_ack": first_ack,
            "second_ack": second_ack, "replayed_task_id": history[-1]["id"],
            "producer_history": history, "same_process_alive_after_replay": True,
            "originals_unchanged": True, "formal_status": result["status"]}
    finally:
        await probe.aclose()
        # Stop only this fixture-owned idle CLI, after its original ACKs.
        await processes.stop(child)
    evidence["stopped_returncode"] = child.returncode
    return evidence
