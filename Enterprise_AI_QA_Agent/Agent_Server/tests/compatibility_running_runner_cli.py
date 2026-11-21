"""A real in-flight native request cannot be converted into retry authority."""
import asyncio
from copy import deepcopy
import json

import httpx

from src.infrastructure.postgres_runtime import postgres_connect
from tests.compatibility_runner_fault_relay import response_gate, native_api_originals
from tests.test_code_review_execution_cli import review_sql_gate, wait_review_gate
from tests.test_compatibility_runner_controlled_case import read_journal


async def preserve_running_runner_review(*, processes, settings, origin, journal, catalog,
        tmp_path, target_requests, pids, deliver_review=False, while_running=None):
    evidence = {}
    async with response_gate(origin, "mode_result", tmp_path / "running-runner-http.json") as (
            base_url, response_entered, response_release, rows):
        def start(name, *, reconcile=False, assignment=None):
            action = ("--recover-mode-assignment", assignment) if assignment is not None else (
                ("--reconcile-only",) if reconcile else ("--once",))
            process = processes.start(name, "-m", "src.application.compatibility.runner_client",
                "--base-url", base_url, "--runner-id", "compatibility-cli",
                "--capabilities", "local_browser,chrome", "--max-parallel", "1",
                "--executor", "server-mode-calls", "--state-file", str(journal), *action)
            pids.append(process.pid)
            return process
        killed = None
        try:
            # The target already replied. Only the original Job's terminal
            # UPDATE is held, returning NEW unchanged after the lock releases.
            async with review_sql_gate(settings, settings.database.postgres_tool_job_table, "UPDATE",
                    "OLD.status='running' AND NEW.status='completed' AND NEW.tool_key='api-test-runner'") as blocker:
                killed = start("running-runner-killed")
                observed = await wait_review_gate(settings, killed, blocker, timeout_seconds=180)
                assert target_requests == ["/reviewed"] and killed.poll() is None
                assert not response_entered.is_set()
                local = read_journal(journal)
                entry, = local["entries"]
                assert entry["phase"] == "executing" and entry["reason"] == "mode_calls_execution_v1"
                task, = json.loads(catalog.read_text())["tasks"]
                assert task["status"] == "assigned" and task["metadata"]["mode_calls_execution_status"] == "running"
                identity = {key: deepcopy(value) for key, value in task["metadata"].items()
                    if key.startswith("mode_calls_execution_") or key == "assignment_id"}
                with postgres_connect(settings) as connection, connection.cursor() as cursor:
                    cursor.execute("SET TRANSACTION READ ONLY")
                    cursor.execute(f"SELECT to_jsonb(t) AS row FROM {settings.database.postgres_tool_job_table} t "
                        "WHERE tool_key='api-test-runner'")
                    original_job, = [row["row"] for row in cursor.fetchall()]
                assert original_job["status"] == "running" and original_job["completed_at"] is None
                assert original_job["output_payload"]["task_result"]["response_status"] == 503
                assert original_job["output_payload"]["task_result"]["status"] == "failed"
                assert original_job["metadata"]["tool_output_observation"]
                evidence.update(killed_pid=killed.pid, blocked_backend=dict(observed),
                    original_journal=local, running_task=task, running_job=original_job)
                (tmp_path / "runner-running-before-kill.json").write_text(
                    json.dumps(evidence, indent=2), encoding="utf-8")
                killed.kill()
                code = await processes.wait(killed, timeout=15)
                assert code != 0
                recovered = start("running-runner-review")
                assert await processes.wait(recovered, timeout=90) == 0
                review = read_journal(journal)
                held, = review["entries"]
                assert held["phase"] == "review" and held["reason"] == "execution_running"
                assert held["task"] == entry["task"] and held["payload"] == entry["payload"]
                query, = [row for row in rows if row["method"] == "GET"
                    and row["path"].endswith("/mode-calls/execution")]
                assert query["status"] == 200
                assert query["response_body"]["status"] == "unknown"
                assert query["response_body"]["reason_code"] == "execution_running"
                assert query["response_body"]["execution_authority"] is False
                assert query["response_body"]["evidence"] is None and query["response_body"]["observation"] is None
                assert not any(row["path"].endswith(("/report", "/artifacts/upload")) for row in rows)
                still_running, = json.loads(catalog.read_text())["tasks"]
                assert still_running["status"] == "assigned"
                assert {key: value for key, value in still_running["metadata"].items() if key in identity} == identity
                assert target_requests == ["/reviewed"] and not response_entered.is_set()
                evidence.update(killed_returncode=code, review_pid=recovered.pid,
                    review_journal=review, unknown_query=query)
                if while_running is not None:
                    evidence["concurrent_query"] = await while_running()
                    assert not response_entered.is_set() and target_requests == ["/reviewed"]
                    assert read_journal(journal) == review
                    with postgres_connect(settings) as connection, connection.cursor() as cursor:
                        cursor.execute("SET TRANSACTION READ ONLY")
                        cursor.execute(f"SELECT to_jsonb(t) AS row FROM {settings.database.postgres_tool_job_table} t "
                            "WHERE id=%s", (original_job["id"],))
                        retained, = [row["row"] for row in cursor.fetchall()]
                    assert retained == original_job
            # Only the old server request is allowed to complete. The review
            # journal does not regain delivery authority when that happens.
            await asyncio.wait_for(response_entered.wait(), timeout=30)
            completed = native_api_originals(settings)
            assert completed["jobs"][0]["id"] == original_job["id"]
            assert completed["jobs"][0]["output_payload"]["task_result"] == original_job["output_payload"]["task_result"]
            current_task, = json.loads(catalog.read_text())["tasks"]
            assert current_task["status"] == "assigned"
            assert current_task["metadata"]["mode_calls_execution_status"] == "completed"
            assert current_task["metadata"]["mode_calls_execution_reference"] == identity["mode_calls_execution_reference"]
            assert current_task["metadata"]["assignment_id"] == identity["assignment_id"]
            assert current_task["metadata"]["report_receipt_sha256"] is None and current_task["result"] == {}
            before = catalog.read_bytes()
            async with httpx.AsyncClient(base_url=origin, timeout=30) as client:
                known = await client.get(f"/api/v1/compatibility/runners/compatibility-cli/tasks/"
                    f"{current_task['task_id']}/mode-calls/execution",
                    params={"assignment_id": current_task["metadata"]["assignment_id"]})
            assert known.status_code == 200 and known.json()["status"] == "available"
            assert known.json()["execution_authority"] is False
            assert known.json()["evidence"]["response"]["mode_call_results"][0]["job_id"] == original_job["id"]
            assert catalog.read_bytes() == before and read_journal(journal) == review
            response_release.set()
            at = len(rows)
            later = start("running-runner-after-finish")
            assert await processes.wait(later, timeout=90) == 0
            assert read_journal(journal) == review and native_api_originals(settings) == completed
            assert all(row["path"].endswith(("/register", "/heartbeat", "/tasks/poll")) for row in rows[at:])
            assert target_requests == ["/reviewed"]
            before_query = catalog.read_bytes(), journal.read_bytes()
            at = len(rows)
            reconcile = start("running-runner-reconcile-only", reconcile=True)
            assert await processes.wait(reconcile, timeout=90) == 0
            read_only, = rows[at:]
            assert read_only["method"] == "GET" and read_only["path"].endswith("/snapshot")
            output = (tmp_path / "running-runner-reconcile-only.stdout").read_text(encoding="utf-8")
            reconciliation = json.loads(output)
            assert reconciliation["status"] == "unknown" and reconciliation["reason_code"] == "server_non_terminal"
            assert reconciliation["execution_authority"] is False
            assert (catalog.read_bytes(), journal.read_bytes()) == before_query
            assert read_journal(journal) == review and native_api_originals(settings) == completed
            assert all(row["status"] == 200 for row in rows)
            assert sum(row["method"] == "POST" and row["path"].endswith("/mode-calls/execute") for row in rows) == 1
            assert sum(row["method"] == "GET" and row["path"].endswith("/mode-calls/execution") for row in rows) == 1
            assert not any(row["path"].endswith(("/report", "/artifacts/upload")) for row in rows)
            evidence.update(after_finish_pid=later.pid, reconcile_pid=reconcile.pid,
                completed_native=completed, completed_task=current_task, available_query=known.json(),
                final_journal=review, reconciliation=reconciliation, final_target_requests=list(target_requests),
                request_counts={"execute": 1, "recovery_query": 1, "upload": 0, "report": 0},
                journal_remains_review=True)
            if deliver_review:
                at = len(rows)
                delivering = start("running-runner-explicit-delivery", assignment=entry["assignment"])
                assert await processes.wait(delivering, timeout=90) == 0
                assert native_api_originals(settings) == completed and target_requests == ["/reviewed"]
                acknowledged = read_journal(journal)
                assert acknowledged["entries"] == acknowledged["pending_poll"] == []
                final_task, = json.loads(catalog.read_text())["tasks"]
                assert final_task["status"] == "completed" and final_task["metadata"]["report_receipt_sha256"]
                assert final_task["metadata"]["assignment_id"] == entry["assignment"]
                assert final_task["metadata"]["mode_calls_execution_reference"] == (
                    current_task["metadata"]["mode_calls_execution_reference"])
                explicit = rows[at:]
                assert not any(row["path"].endswith(("/mode-calls/execute", "/tasks/poll")) for row in explicit)
                assert not any("/tasks?" in row["path"] for row in explicit)
                assert sum(row["method"] == "GET" and row["path"].endswith("/mode-calls/execution")
                    for row in explicit) == 1
                assert sum(row["method"] == "POST" and row["path"].endswith("/artifacts/upload")
                    for row in explicit) == 1
                assert sum(row["method"] == "POST" and row["path"].endswith("/report") for row in explicit) == 1
                assert all(row["status"] == 200 for row in explicit)
                evidence["explicit_delivery"] = {"pid": delivering.pid, "assignment_id": entry["assignment"],
                    "requests": explicit, "final_task": final_task, "acknowledged_journal": acknowledged,
                    "additional_native_executions": 0, "original_native_unchanged": True}
            return evidence
        finally:
            response_release.set()
            if killed is not None and killed.poll() is None:
                killed.kill()
                await processes.wait(killed, timeout=15)
            with (tmp_path / "running-runner-review.json").open("x", encoding="utf-8") as output:
                json.dump(evidence, output, indent=2)
