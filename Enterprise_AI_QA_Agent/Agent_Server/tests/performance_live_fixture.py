"""Shared observation of formal cleanup receipts in performance live fixtures."""
import asyncio
import json

from psycopg import sql

from src.infrastructure.postgres_runtime import postgres_connect


async def wait_cleanup_receipts(settings, child, *, expected_count, evidence, timeout_seconds=60):
    # Reuse the existing live fixtures' bounded wait. Failed commands remain
    # failed even when a later target query authorizes quota finalization.
    deadline = asyncio.get_running_loop().time() + timeout_seconds
    while asyncio.get_running_loop().time() < deadline:
        assert child.poll() is None, "production cleanup Worker exited before durable receipt"
        with postgres_connect(settings) as conn, conn.cursor() as cur:
            table = settings.database.postgres_resource_cleanup_table
            cur.execute("SELECT to_regclass(%s) AS existing", (table,))
            if cur.fetchone()["existing"]:
                cur.execute(sql.SQL("SELECT * FROM {} ORDER BY task_id").format(sql.Identifier(table)))
                receipts = [dict(row) for row in cur.fetchall()]
                evidence.write_text(json.dumps(receipts, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
                failed = [row for row in receipts if row["status"] in {"failed", "skipped"}]
                assert not failed, "cleanup receipt failed: " + "; ".join(
                    f"task_id={row['task_id']} status={row['status']} error_type={row['error_type']}" for row in failed)
                if len(receipts) == expected_count and all(row["status"] == "completed" for row in receipts):
                    return receipts
        await asyncio.sleep(.2)
    raise TimeoutError(f"durable cleanup receipts missing: expected={expected_count}; see {evidence.name}")
