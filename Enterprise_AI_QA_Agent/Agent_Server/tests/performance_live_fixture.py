"""Shared observation of formal cleanup receipts in performance live fixtures."""
import asyncio
import json
import subprocess

from psycopg import sql

from src.infrastructure.postgres_runtime import postgres_connect
from src.application.performance.jmeter_engine_adapter import JMeterEngineAdapter


def cached_jmeter_adapter(image=""):
    """Freeze the existing default image's local ID; never fetch an image.

    Reference: test_performance_jmeter_default_image_live's cached inspection
    and --pull=never. A stale local ID is not the production version contract;
    select the production default before freezing the currently cached ID.
    """
    selected = image or JMeterEngineAdapter.default_image
    result = subprocess.run(["docker", "image", "inspect", selected, "--format", "{{.Id}}"],
        capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, ("JMeter acceptance requires the selected cached image", selected,
        result.stdout, result.stderr)
    identity = result.stdout.strip()
    assert identity.startswith("sha256:") and len(identity) == 71
    return JMeterEngineAdapter(image=identity)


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
