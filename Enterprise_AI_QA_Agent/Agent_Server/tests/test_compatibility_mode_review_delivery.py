"""Explicit review delivery uses the existing original-evidence recovery rule."""
import asyncio
from copy import deepcopy
import json
import sqlite3
import sys
from urllib import error

import pytest

from src.application.compatibility import runner_client as module
from src.schemas.compatibility_runner import CompatibilityTaskRequeueRequest
from tests.test_compatibility_mode_execution_recovery import (
    QUERY, EXECUTE, PREFIX, MARKER, Transport, client_for, connected, ControlledRuntime,
)


def pending_review(h, tmp_path, monkeypatch, *, saved=True):
    path = tmp_path / "review.sqlite3"
    runtime = ControlledRuntime(h)
    h.app.state.tool_runtime_service = runtime
    transport = Transport(h)
    monkeypatch.setattr(module, "_json_request", transport)
    client = client_for(path)
    client.register()
    client.journal.enqueue([h.first])
    assignment = h.first["metadata"]["assignment_id"]
    client.journal.update(assignment, "executing")
    assert client.journal.mark_mode_execution(h.first)
    # Same persisted review reached by the real running production sample §686.
    client.journal.update(assignment, "review", reason="execution_running")
    client.close()
    if saved:
        response = h.http.post(EXECUTE, params={"assignment_id": assignment})
        assert response.status_code == 200, response.text
    return path, assignment, runtime, transport


def test_explicit_review_delivers_only_the_identified_original_without_poll_or_execute(connected, tmp_path, monkeypatch):
    h = connected
    path, assignment, runtime, transport = pending_review(h, tmp_path, monkeypatch)
    original_task = deepcopy(h.service._tasks["task"])
    client = client_for(path, executor="dry-run")
    try:
        # Another queued assignment must never be picked up by this operation.
        client.journal.enqueue([{**h.first, "task_id": "unrelated",
            "metadata": {**h.first["metadata"], "assignment_id": "unrelated-assignment"}}])
        unrelated, = [row for row in client.journal.entries() if row["assignment"] != assignment]
        at = len(transport.requests)
        assert client.recover_mode_assignment(assignment) == 1
        assert client.journal.entries() == [unrelated]
        requests = transport.requests[at:]
        assert sum(method == "GET" and url.split("?")[0] == QUERY for method, url, _ in requests) == 1
        assert not any(url.split("?")[0] == EXECUTE or url.split("?")[0].endswith("/tasks/poll")
            or "/tasks?" in url for _, url, _ in requests)
        assert h.service._tasks["task"].status == "completed" and len(runtime.calls) == 2
        assert h.service._tasks["task"].metadata["assignment_id"] == original_task.metadata["assignment_id"]
        assert h.service._tasks["task"].metadata["mode_calls_execution_id"] == original_task.metadata["mode_calls_execution_id"]
    finally:
        client.close()


@pytest.mark.parametrize("phase,reason", [
    ("review", "unknown_executing"), ("review", "unknown_uploading"), ("review", "execution_result_unbound"),
    ("review", "assignment_superseded"), ("conflict", None), ("queued", None),
    ("executing", MARKER), ("report_ready", None),
])
def test_unrelated_or_unproven_review_is_rejected_before_network(connected, tmp_path, monkeypatch, phase, reason):
    h = connected
    path, assignment, _, transport = pending_review(h, tmp_path, monkeypatch)
    client = client_for(path)
    try:
        client.journal.update(assignment, phase, reason=reason,
            **({"payload": {"status": "completed", "result": {}}} if phase == "report_ready" else {}))
        original = path.read_bytes(), client.journal.entries()
        at = len(transport.requests)
        with pytest.raises(RuntimeError, match="running"):
            client.recover_mode_assignment(assignment)
        assert transport.requests[at:] == [] and (path.read_bytes(), client.journal.entries()) == original
    finally:
        client.close()


def test_unknown_assignment_is_rejected_before_network(connected, tmp_path, monkeypatch):
    path, _, _, transport = pending_review(connected, tmp_path, monkeypatch)
    client = client_for(path)
    try:
        at = len(transport.requests)
        with pytest.raises(RuntimeError, match="running"):
            client.recover_mode_assignment("not-the-original-assignment")
        assert transport.requests[at:] == []
    finally:
        client.close()


def test_still_running_review_remains_unknown_without_delivery(connected, tmp_path, monkeypatch):
    h = connected
    path, assignment, runtime, transport = pending_review(h, tmp_path, monkeypatch, saved=False)
    asyncio.run(h.service.begin_mode_call_execution("original", "task", assignment_id=assignment))
    client = client_for(path)
    try:
        before = client.journal.entries()
        at = len(transport.requests)
        assert client.recover_mode_assignment(assignment) == 0
        assert client.journal.entries() == before and runtime.calls == []
        assert not any(url.split("?")[0] == EXECUTE or url.endswith(("/report", "/artifacts/upload", "/tasks/poll"))
            for _, url, _ in transport.requests[at:])
    finally:
        client.close()


def test_current_assignment_drift_cannot_deliver_original_review(connected, tmp_path, monkeypatch):
    h = connected
    path, assignment, runtime, transport = pending_review(h, tmp_path, monkeypatch)
    asyncio.run(h.service.requeue_tasks(CompatibilityTaskRequeueRequest(task_ids=["task"], statuses=["assigned"])))
    asyncio.run(h.service.poll_tasks("original"))
    client = client_for(path)
    try:
        at = len(transport.requests)
        assert client.recover_mode_assignment(assignment) == 0
        entry, = client.journal.entries()
        assert entry["phase"] == "review" and entry["reason"] == "assignment_superseded"
        assert h.service._tasks["task"].result == {} and len(runtime.calls) == 2
        assert not any(url.split("?")[0] == EXECUTE or url.endswith("/report")
            for _, url, _ in transport.requests[at:])
    finally:
        client.close()


def test_verified_result_save_failure_preserves_review_and_never_delivers(connected, tmp_path, monkeypatch):
    path, assignment, runtime, transport = pending_review(connected, tmp_path, monkeypatch)
    client = client_for(path)
    try:
        with client.journal._db:
            client.journal._db.execute("""CREATE TRIGGER block_review_release BEFORE UPDATE OF phase ON entries
                WHEN NEW.phase='executed' BEGIN SELECT RAISE(FAIL, 'controlled result save failure'); END""")
        before = client.journal.entries()
        at = len(transport.requests)
        with pytest.raises(sqlite3.DatabaseError):
            client.recover_mode_assignment(assignment)
        assert client.journal.entries() == before and len(runtime.calls) == 2
        assert not any(url.split("?")[0] == EXECUTE or url.endswith("/report")
            for _, url, _ in transport.requests[at:])
    finally:
        client.close()


def test_assignment_changes_after_query_cannot_deliver_a_stale_report(connected, tmp_path, monkeypatch):
    h = connected
    path, assignment, runtime, transport = pending_review(h, tmp_path, monkeypatch)
    def replace_assignment():
        asyncio.run(h.service.requeue_tasks(CompatibilityTaskRequeueRequest(task_ids=["task"], statuses=["assigned"])))
        asyncio.run(h.service.poll_tasks("original"))
    transport.after_query = replace_assignment
    client = client_for(path)
    try:
        at = len(transport.requests)
        assert client.recover_mode_assignment(assignment) == 0
        entry, = client.journal.entries()
        assert entry["phase"] == "conflict" and entry["payload"]["assignment_id"] == assignment
        assert h.service._tasks["task"].result == {} and len(runtime.calls) == 2
        assert not any(url.split("?")[0] == EXECUTE or url.endswith("/report")
            for _, url, _ in transport.requests[at:])
    finally:
        client.close()


def test_explicit_report_ack_loss_reuses_saved_report_on_normal_restart(connected, tmp_path, monkeypatch):
    path, assignment, runtime, transport = pending_review(connected, tmp_path, monkeypatch)
    transport.drop_report = True
    client = client_for(path)
    try:
        with pytest.raises(module.error.URLError):
            client.recover_mode_assignment(assignment)
        entry, = client.journal.entries()
        assert entry["phase"] == "report_ready"
    finally:
        client.close()
    at = len(transport.requests)
    restarted = client_for(path)
    try:
        restarted.register()
        assert restarted.run_once() == 1 and restarted.journal.entries() == []
        assert len(runtime.calls) == 2
        assert not any(url.split("?")[0] in {EXECUTE, QUERY} or url.endswith("/artifacts/upload")
            for _, url, _ in transport.requests[at:])
        reports = [body for _, url, body in transport.requests if url.endswith("/report")]
        assert len(reports) == 2 and reports[0] == reports[1]
    finally:
        restarted.close()


def test_explicit_query_failure_preserves_original_review_without_private_logs(connected, tmp_path, monkeypatch, caplog):
    path, assignment, _, transport = pending_review(connected, tmp_path, monkeypatch)
    client = client_for(path)
    try:
        original = client.journal.entries()
        def fail_query(base, url, **kwargs):
            if url.split("?")[0] == QUERY:
                raise module.error.URLError("private-mode-query-failure")
            return transport(base, url, **kwargs)
        monkeypatch.setattr(module, "_json_request", fail_query)
        with pytest.raises(module.error.URLError):
            client.recover_mode_assignment(assignment)
        assert client.journal.entries() == original
        assert "private-mode-query-failure" not in caplog.text
    finally:
        client.close()


def test_explicit_delivery_lost_report_ack_resumes_only_the_identical_saved_report(
        connected, tmp_path, monkeypatch):
    h = connected
    path, assignment, runtime, transport = pending_review(h, tmp_path, monkeypatch)
    client = client_for(path)
    try:
        transport.drop_report = True
        with pytest.raises(error.URLError):
            client.recover_mode_assignment(assignment)
        entry, = client.journal.entries()
        assert entry["phase"] == "report_ready" and len(runtime.calls) == 2
    finally:
        client.close()
    before = deepcopy(h.service._tasks["task"])
    recovered = client_for(path)
    try:
        recovered.register()
        at = len(transport.requests)
        assert recovered.run_once() == 1
        assert recovered.journal.entries() == [] and h.service._tasks["task"] == before
        after = transport.requests[at:]
        assert not any(url.split("?")[0] in {EXECUTE, QUERY}
            or url.endswith(("/artifacts/upload", "/tasks/poll")) for _, url, _ in after)
        reports = [payload for _, url, payload in transport.requests if url.endswith("/report")]
        assert len(reports) == 2 and reports[0] == reports[1] and len(runtime.calls) == 2
    finally:
        recovered.close()


@pytest.mark.parametrize("failure", ["transport", "private-format"])
def test_explicit_query_failure_preserves_original_review_without_delivery(
        connected, tmp_path, monkeypatch, caplog, failure):
    path, assignment, runtime, transport = pending_review(connected, tmp_path, monkeypatch)
    def broken(base_url, path, **kwargs):
        if path.split("?")[0] == QUERY:
            if failure == "transport":
                raise error.URLError("controlled test network failure")
            return {"private-result": "PRIVATE_REVIEW_RESULT"}
        return transport(base_url, path, **kwargs)
    monkeypatch.setattr(module, "_json_request", broken)
    client = client_for(path)
    try:
        before = client.journal.entries()
        with pytest.raises(error.URLError if failure == "transport" else module.CompatibilityModeExecutionRecoveryError):
            client.recover_mode_assignment(assignment)
        assert client.journal.entries() == before and len(runtime.calls) == 2
        assert "PRIVATE_REVIEW_RESULT" not in caplog.text
        assert not any(url.endswith("/report") for _, url, _ in transport.requests)
    finally:
        client.close()


def test_explicit_cli_requires_existing_journal_before_registration(tmp_path, monkeypatch, capsys):
    path = tmp_path / "absent.sqlite3"
    monkeypatch.setattr(sys, "argv", ["runner", "--state-file", str(path),
        "--recover-mode-assignment", "original-assignment"])
    with pytest.raises(SystemExit) as error:
        module.main()
    assert error.value.code == 2 and not path.exists()
    assert "existing Runner journal" in capsys.readouterr().err


def test_explicit_cli_calls_the_same_original_recovery_and_not_the_execution_loop(connected, tmp_path, monkeypatch):
    path, assignment, runtime, transport = pending_review(connected, tmp_path, monkeypatch)
    at = len(transport.requests)
    monkeypatch.setattr(sys, "argv", ["runner", "--base-url", "http://test", "--runner-id", "original",
        "--state-file", str(path), "--recover-mode-assignment", assignment])
    module.main()
    with sqlite3.connect(path) as db:
        assert db.execute("SELECT count(*) FROM entries").fetchone()[0] == 0
    assert len(runtime.calls) == 2
    assert not any(url.split("?")[0] == EXECUTE or url.split("?")[0].endswith("/tasks/poll")
        for _, url, _ in transport.requests[at:])
