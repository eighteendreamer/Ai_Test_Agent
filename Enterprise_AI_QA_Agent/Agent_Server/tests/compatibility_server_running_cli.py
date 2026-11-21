"""An API killed before native terminal commit grants no result delivery."""
import json

from tests.compatibility_runner_fault_relay import response_gate, native_api_originals
from tests.test_code_review_execution_cli import review_sql_gate, wait_review_gate, kill_review_at_gate
from tests.test_compatibility_runner_controlled_case import read_journal


async def kill_running_server(*, processes, settings, origin, journal, catalog,
        tmp_path, target_requests, pids, api, restart_server):
    evidence = {}
    async with response_gate(origin, "mode_result", tmp_path / "server-running-http.json",
            expected_server_loss=True) as (base_url, response_entered, response_release, rows):
        def start(name, *, reconcile=False):
            child = processes.start(name, "-m", "src.application.compatibility.runner_client",
                "--base-url", base_url, "--runner-id", "compatibility-cli",
                "--capabilities", "local_browser,chrome", "--max-parallel", "1",
                "--executor", "server-mode-calls", "--state-file", str(journal),
                "--reconcile-only" if reconcile else "--once")
            pids.append(child.pid)
            return child
        runner = None
        try:
            async with review_sql_gate(settings, settings.database.postgres_tool_job_table, "UPDATE",
                    "OLD.status='running' AND NEW.status='completed' AND NEW.tool_key='api-test-runner'") as blocker:
                runner = start("server-running-runner-killed")
                observed = await wait_review_gate(settings, runner, blocker, timeout_seconds=180)
                assert not response_entered.is_set() and target_requests == ["/reviewed"]
                original_journal = read_journal(journal)
                entry, = original_journal["entries"]
                assert entry["phase"] == "executing" and entry["reason"] == "mode_calls_execution_v1"
                original_task, = json.loads(catalog.read_text())["tasks"]
                assert original_task["status"] == "assigned"
                assert original_task["metadata"]["mode_calls_execution_status"] == "running"
                assert original_task["metadata"].get("mode_calls_execution_result_artifact_id") is None
                original_native = native_api_originals(settings, expected_status="running")
                job, = original_native["jobs"]
                assert job["completed_at"] is None and job["metadata"]["tool_output_observation"]
                assert job["output_payload"]["task_result"]["response_status"] == 503
                assert job["output_payload"]["task_result"]["status"] == "failed"
                evidence.update(original_journal=original_journal, original_task=original_task,
                    original_native=original_native, killed_runner_pid=runner.pid,
                    killed_api_pid=api.pid, blocked_backend=dict(observed), blocker_pid=blocker)
                (tmp_path / "server-running-before-kill.json").write_text(
                    json.dumps(evidence, indent=2), encoding="utf-8")
                runner.kill()
                code = await processes.wait(runner, timeout=15)
                assert code != 0
                await kill_review_at_gate(settings, processes, api, observed, blocker)
                assert api.poll() is not None and api.returncode != 0
                evidence.update(killed_runner_returncode=code, killed_api_returncode=api.returncode)
            # The killed backend cannot complete its blocked native UPDATE.
            before_restart = catalog.read_bytes()
            retained = native_api_originals(settings, expected_status="running")
            assert retained == original_native
            evidence["server_restart"] = await restart_server(stopped=True)
            assert catalog.read_bytes() == before_restart
            assert native_api_originals(settings, expected_status="running") == original_native
            cold = start("server-running-runner-cold")
            assert await processes.wait(cold, timeout=90) == 0
            held = read_journal(journal)
            review, = held["entries"]
            assert review["phase"] == "review" and review["reason"] == "execution_running"
            assert review["task"] == entry["task"] and review["payload"] == entry["payload"]
            query, = [row for row in rows if row["method"] == "GET"
                and row["path"].endswith("/mode-calls/execution")]
            assert query["status"] == 200
            assert query["response_body"]["status"] == "unknown"
            assert query["response_body"]["reason_code"] == "execution_running"
            assert query["response_body"]["execution_authority"] is False
            assert query["response_body"]["evidence"] is query["response_body"]["observation"] is None
            at = len(rows)
            later = start("server-running-runner-later")
            assert await processes.wait(later, timeout=90) == 0
            assert read_journal(journal) == held
            assert all(row["path"].endswith(("/register", "/heartbeat", "/tasks/poll")) for row in rows[at:])
            before_read = catalog.read_bytes(), journal.read_bytes()
            at = len(rows)
            reconcile = start("server-running-reconcile-only", reconcile=True)
            assert await processes.wait(reconcile, timeout=90) == 0
            snapshot, = rows[at:]
            assert snapshot["method"] == "GET" and snapshot["path"].endswith("/snapshot")
            result = json.loads((tmp_path / "server-running-reconcile-only.stdout").read_text(encoding="utf-8"))
            assert result["status"] == "unknown" and result["reason_code"] == "server_non_terminal"
            assert result["execution_authority"] is False
            assert (catalog.read_bytes(), journal.read_bytes()) == before_read
            assert native_api_originals(settings, expected_status="running") == original_native
            final_task, = json.loads(catalog.read_text())["tasks"]
            assert final_task == original_task
            assert target_requests == ["/reviewed"] and not response_entered.is_set()
            assert not any(row["path"].endswith(("/report", "/artifacts/upload")) for row in rows)
            executions = [row for row in rows if row["method"] == "POST"
                and row["path"].endswith("/mode-calls/execute")]
            execution, = executions
            assert execution["status"] == 502
            assert execution["response_body"]["detail"] == "injected_server_transport_loss"
            evidence.update(cold_pid=cold.pid, later_pid=later.pid, reconcile_pid=reconcile.pid,
                final_journal=held, final_task=final_task, unknown_query=query,
                reconciliation=result, original_native_unchanged=True,
                request_counts={"execute": 1, "query": 1, "upload": 0, "report": 0},
                target_requests=list(target_requests))
            return evidence
        finally:
            response_release.set()
            if runner is not None and runner.poll() is None:
                runner.kill()
                await processes.wait(runner, timeout=15)
            (tmp_path / "server-running-recovery.json").write_text(json.dumps(evidence, indent=2), encoding="utf-8")
