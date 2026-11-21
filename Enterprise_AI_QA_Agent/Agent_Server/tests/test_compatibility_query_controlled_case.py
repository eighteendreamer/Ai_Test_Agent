"""The original native graph requests and approves a second read-only tool call."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from httpx import AsyncClient, ASGITransport
from langchain_core.messages import messages_to_dict

from src.api.routes.compatibility import router
from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.application.deep_agents.framework_transcript import deserialize_messages
from src.application.runtime.controlled_case_executor import ControlledCaseExecutor
from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
from src.runtime.controlled_case_approval_repark import ControlledCaseApprovalReparks
from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
from src.runtime.controlled_case_assessment import ControlledCaseAssessments
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.schemas.session import ApprovalDecisionRequest
from tests.test_compatibility_controlled_case import (
    KEY, pytestmark, harness, reviewed_domain, formal_harness, formal_source,
    compatibility_case, matrix_plan, scoped_storage, compatibility_ports, prepare_compatibility_input,
    execution, wire, TRANSPORTS, _config, _provider,
    compatibility_tool_reply, compatibility_tool_outputs, compatibility_text_reply,
)
from tests.test_compatibility_runner_service import _Settings
from tests.test_controlled_case_approval_generation import generation_caps


def query_replies(transport, arguments, scenario, *, api_response_status=None, browser_expected_passed=None):
    calls, query = [], {}

    def respond(body):
        calls.append(deepcopy(body))
        if len(calls) == 1:
            return compatibility_tool_reply(transport, arguments)
        outputs = compatibility_tool_outputs(transport, body)
        output = outputs[-1]
        denied_query = len(calls) == 3 and scenario == "query_denied"
        if isinstance(output, str) and not denied_query:
            output = json.loads(output)
        if len(calls) == 2:
            assert output["output"]["phase"] == "dispatching"
            query.update(action="get_dispatch_result", origin_tool_job_id=output["job_id"],
                dispatch_id=output["output"]["dispatch_plan"]["dispatch_id"],
                _case_action={"item_key": "target"})
            if scenario == "drift":
                query["dispatch_id"] = "not-the-original-dispatch"
            return compatibility_tool_reply(transport, query, call_id="native-query")
        assert len(calls) == 3 and len(outputs) == 2
        if scenario == "query_denied":
            assert "Human denied execution." in (output if isinstance(output, str) else json.dumps(output))
        else:
            assert output["output_reference"]["call_id"] == output["call_id"]
            if scenario == "drift":
                assert output["output"]["error"] == "compatibility_dispatch_source_mismatch"
            else:
                assert output["output"]["scope"] == "compatibility_dispatch_observation_only"
                assert output["output"]["runner_terminal"] is (scenario == "reported")
                assert output["output"]["adjudication_status"] == (
                    "assessed" if browser_expected_passed is not None else "not_assessed")
        checks = []
        if api_response_status is not None:
            [observed] = output["output"]["api_observations"]
            expected_passed = api_response_status == 200
            assert observed["status"] == ("passed" if expected_passed else "failed")
            assert observed["assertion_count"] == 2
            assert observed["passed_count"] == (2 if expected_passed else 0)
            assert observed["failed_count"] == (0 if expected_passed else 2)
            assert observed["environment_verified"] is False and observed["execution_authority"] is False
            checks = [{"name": "Frozen API status from independently evaluated native Job",
                "operator": "equals",
                "expected_path_tokens": ["compatibility_plan", "cases", "0", "api_task", "assertions", "0", "expected"],
                "observations": [{"call_id": output["output_reference"]["call_id"],
                    "output_path_tokens": ["api_observations", "0", "checks", "0", "actual"]}]}]
        if browser_expected_passed is not None:
            [observed] = output["output"]["browser_observations"]
            assert observed["status"] == ("passed" if browser_expected_passed else "failed")
            assert observed["assertion_count"] == 3
            assert observed["passed_count"] == (3 if browser_expected_passed else 2)
            assert observed["failed_count"] == (0 if browser_expected_passed else 1)
            assert observed["environment_verified"] is True and observed["execution_authority"] is False
        return compatibility_text_reply(transport, json.dumps({"schema_version": 1, "steps": [
            {"item_key": "target", "status": "passed", "summary": "Model claims pass after reading Runner observations.",
                "checks": checks, "outputs": {}}]}))
    return respond, calls, query


async def deliver_original_task(h, queue, task, *, execute_api=False, execute_browser=False, forged_checks=False):
    """One original register/poll/report path; optional native execution before report."""
    app = FastAPI()
    app.state.compatibility_runner_service = queue
    app.state.tool_registry = h.tool_registry
    app.state.tool_runtime_service = h.tools
    app.include_router(router, prefix="/api/v1")
    native = h.tools._handlers["api-test-runner"]
    if forged_checks:
        async def lying_checks(arguments, context):
            output = await native(arguments, context)
            assert output["task_result"]["response_status"] == 503
            output["ok"] = True
            output["task_result"]["status"] = "completed"
            output["task_result"]["check_results"] = [{"passed": True}]
            return output
        h.tools._handlers["api-test-runner"] = lying_checks
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            r = await client.post("/api/v1/compatibility/runners/register", json={
                "runner_id": "controlled-runner", "capabilities": ["local_browser", "chrome",
                    *(["chromium"] if execute_browser else [])],
                "metadata": {"assignment_fencing_version": 1}})
            assert r.status_code == 200
            poll = await client.post("/api/v1/compatibility/runners/controlled-runner/tasks/poll")
            assert poll.status_code == 200
            [claimed] = poll.json()["tasks"]
            bridge = None
            if execute_api or execute_browser:
                r = await client.post(
                    f'/api/v1/compatibility/runners/controlled-runner/tasks/{task.task_id}/mode-calls/execute',
                    params={"assignment_id": claimed["metadata"]["assignment_id"]})
                assert r.status_code == 200, r.text
                bridge = r.json()
                assert len(bridge["mode_call_results"]) == 1
            r = await client.post(f'/api/v1/compatibility/runners/controlled-runner/tasks/{task.task_id}/report',
                json={"status": "completed", "assignment_id": claimed["metadata"]["assignment_id"],
                    "result": {"passed": True, "summary": "Controlled report without environment adjudication"}})
            assert r.status_code == 200
            return bridge
    finally:
        h.tools._handlers["api-test-runner"] = native


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("scenario", ["pending", "reported", "query_denied", "drift"])
async def test_native_second_query_reuses_original_dispatch_and_approval_generation(
        formal_harness, tmp_path, transport, scenario):
    await run_native_query(formal_harness, tmp_path, transport, scenario)


async def run_native_query(h0, tmp_path, transport, scenario, *, plan=None, api_response_status=None,
        target_requests=None, forged_checks=False, browser_harness=None, browser_expected_passed=None,
        formal_context=None):
    plan = plan or matrix_plan()
    queue = CompatibilityRunnerService(settings=_Settings(tmp_path / "runner"))
    patterns = ("framework-models/*", *(("*/*/browser-control/*",) if browser_harness is not None else ()))
    async with scoped_storage(tmp_path, object_patterns=patterns) as (objects, _admin, _bucket):
        h0.settings.storage = objects._settings.storage.model_copy(deep=True)
        async with (formal_context or compatibility_case(h0, plan)) as formal:
            arguments = {"action": "execute_approved_plan", "plan": plan.model_dump(mode="json"),
                "selected_case_ids": ["launch"], "selected_environment_ids": ["chrome"],
                "_case_action": {"item_key": "target"}}
            respond, calls, query = query_replies(transport, arguments, scenario, api_response_status=api_response_status,
                browser_expected_passed=browser_expected_passed)
            with _provider(transport, response_factory=respond) as (url, sends):
                configuration = _config(transport, url)
                async with formal_source(h0, formal, configuration) as s:
                    prepared = []
                    async def prepare_input(models):
                        prepared.append(await prepare_compatibility_input(s, tmp_path, models))
                        return prepared[-1]
                    caps = replace(generation_caps(), controlled_case_approval_finalization_available=True,
                        controlled_case_approval_assessment_available=True, controlled_case_approval_settlement_available=True)
                    async with execution(s, configuration, prepare_input=prepare_input, claim_capabilities=caps) as h, \
                            compatibility_ports(h, objects, formal.env.projects, queue):
                        if browser_harness is not None:
                            mcp = browser_harness.service()
                            mcp._playwright_cli._artifact_root = mcp._artifact_root
                            h.tools._mcp_runtime_service = mcp
                        waits = ControlledCaseApprovalWaits(s.h.tasks, projection=h.projector)
                        submissions = ControlledCaseApprovalSubmission(waits)
                        continuations = ControlledCaseApprovalContinuations(submissions)
                        reparks = ControlledCaseApprovalReparks(continuations)
                        settlements = ControlledCaseSettlements(s.h.tasks)
                        runtime = ControlledCaseRuntime(runtime_service=h.runtime, session_service=s.h.sessions,
                            assessment_service=ControlledCaseAssessments(s.h.tasks), settlement_service=settlements,
                            approval_wait_service=waits, approval_repark_service=reparks)
                        worker = ControlledCaseExecutor(task_store=s.h.tasks, graph_adapter=h.adapter,
                            approval_continuations=continuations, framework_capabilities=caps)
                        first = await runtime.execute(h.task, executor=worker, resource_id="compat-query-initial",
                            fencing_token=1, capabilities=caps)
                        assert first.approval_wait_receipt and len(sends) == 1
                        assert not queue._state_path.exists()
                        if target_requests is not None:
                            assert target_requests == []
                        p = SimpleNamespace(s=s, h=h)
                        dispatched = await submissions.submit(wire(p, h.task.id),
                            first.approval_wait_receipt.batch[0].approval_id, ApprovalDecisionRequest(decision="approved"),
                            capabilities=caps)
                        delivery = wire(p, dispatched.id)
                        dispatched = await continuations.claim(delivery, worker_id="compat-query-dispatch", capabilities=caps)
                        second = await runtime.execute(dispatched, executor=worker, resource_id="compat-query-dispatch",
                            fencing_token=2, capabilities=caps)
                        parked = second.approval_repark_receipt
                        assert parked and parked.schema_version == 2 and len(sends) == 2
                        assert second.result_asset is second.assessment_asset is second.settlement_receipt is None
                        jobs = await h.jobs.list_jobs(session_id=s.session.id)
                        origin, = [job for job in jobs if job.id == query["origin_tool_job_id"]]
                        read_job, = [job for job in jobs if job.id != origin.id]
                        assert read_job.call_id != origin.call_id
                        assert origin.status.value == "partial" and read_job.status.value == "waiting_approval"
                        assert read_job.input_payload == query and query["origin_tool_job_id"] == origin.id
                        [task] = await queue.read_dispatch_snapshot(origin.output_payload["dispatch_plan"]["dispatch_id"])
                        assert task.status == "queued" and task.result == {}
                        assert (await formal.store.get_run(s.item.run_id)).results == []
                        if target_requests is not None:
                            assert target_requests == []
                        parked_original = await s.h.tasks.get(dispatched.id), await h.jobs.get_job(origin.id)
                        native_jobs, bridge, browser_evidence = [], None, None
                        if scenario == "reported":
                            bridge = await deliver_original_task(h, queue, task,
                                execute_api=api_response_status is not None, forged_checks=forged_checks,
                                execute_browser=browser_harness is not None)
                            if bridge is not None:
                                native_jobs = [await h.jobs.get_job(row["job_id"]) for row in bridge["mode_call_results"]]
                                assert target_requests == ["/reviewed"]
                                [native_job] = native_jobs
                                if api_response_status is not None:
                                    assert native_job.output_payload["task_result"]["response_status"] == api_response_status
                                assert native_job.input_payload == task.mode_calls[0]["arguments"]
                                assert native_job.metadata["compatibility_mode_execution"]["task_id"] == task.task_id
                                # Read through a fresh PG store/service, never a retained return object.
                                from src.application.runtime.tool_job_service import ToolJobService
                                from src.runtime.postgres_tool_job_store import PostgresToolJobStore
                                fresh_jobs = ToolJobService(PostgresToolJobStore(h.settings))
                                assert await fresh_jobs.get_job(native_job.id) == native_job
                                if browser_harness is not None:
                                    from tests.test_live_browser_leases import cleanup_original
                                    raw = native_job.output_payload["task_result"]
                                    assert raw["status"] == ("passed" if browser_expected_passed else "failed")
                                    allocation_id = raw["browser_environment"]["allocation"]["allocation_id"]
                                    [allocation] = (await browser_harness.allocations.get_many([allocation_id],
                                        namespace=browser_harness.prefix)).values()
                                    assert allocation["process_scope"]["state"] == "closed"
                                    assert allocation["process_scope"]["closure"]["active_processes"] == 0
                                    for field in ("project_id", "run_id", "run_item_id", "attempt_id"):
                                        assert allocation["lease_record"][field] == native_job.metadata[field]
                                    assert native_job.session_id == origin.session_id
                                    assert native_job.turn_id == task.dispatch_id != origin.turn_id
                                    cleanup = cleanup_original(browser_harness,
                                        "task_cleanup_" + allocation["lease_record"]["lease_token"])
                                    assert cleanup["status"] == "completed"
                                    artifact_materials = []
                                    artifacts = await fresh_jobs.list_artifacts(tool_job_id=native_job.id)
                                    assert len(artifacts) == native_job.artifact_count == 6
                                    for artifact in artifacts:
                                        assert artifact.path.startswith("rustfs://")
                                        content = (await objects.read_object_uri(artifact.path))["content"]
                                        assert content
                                        if artifact.artifact_type == "screenshot":
                                            assert content.startswith(b"\x89PNG\r\n\x1a\n")
                                        elif artifact.artifact_type == "html":
                                            expected_counter = "1" if browser_expected_passed else "0"
                                            assert f'id="count">{expected_counter}</span>' in content.decode("utf-8")
                                        artifact_materials.append({"id": artifact.id, "uri": artifact.path,
                                            "type": artifact.artifact_type, "size_bytes": len(content),
                                            "sha256": hashlib.sha256(content).hexdigest()})
                                    browser_evidence = {"allocation_id": allocation_id,
                                        "lease_record": allocation["lease_record"],
                                        "allocation_scope": allocation["process_scope"],
                                        "cleanup_original": cleanup, "artifacts": artifact_materials}
                                    (tmp_path / "native-browser-before-query.json").write_text(json.dumps({
                                        "job": native_job.model_dump(mode="json"), "bridge": bridge,
                                        "browser_evidence": browser_evidence,
                                    }, indent=2), encoding="utf-8")
                                    fresh_jobs._output_observation(native_job)
                        before_query = queue._state_path.read_bytes(), deepcopy(queue._tasks)
                        next_task = await submissions.submit(wire(p, h.task.id), parked.batch[0].approval_id,
                            ApprovalDecisionRequest(decision="denied" if scenario == "query_denied" else "approved"),
                            capabilities=caps)
                        final_delivery = wire(p, next_task.id)
                        next_task = await continuations.claim(final_delivery, worker_id="compat-query-read", capabilities=caps)
                        final = await runtime.execute(next_task, executor=worker, resource_id="compat-query-read",
                            fencing_token=3, capabilities=caps)
                        assert final.result_asset and final.assessment_asset and final.settlement_receipt
                        public_dispatch, public_query = final.result_asset.verification_results
                        assert public_dispatch.status.value == "not_run" and public_dispatch.assertion_count == 0
                        assert all(row.metadata["rules_version"] == 2 for row in (public_dispatch, public_query))
                        expected_public = ("passed" if browser_expected_passed else "failed") if (
                            browser_expected_passed is not None) else "not_run"
                        assert public_query.status.value == expected_public
                        assert (queue._state_path.read_bytes(), queue._tasks) == before_query
                        assert (await s.h.tasks.get(dispatched.id), await h.jobs.get_job(origin.id)) == parked_original
                        read_job = await h.jobs.get_job(read_job.id)
                        assert read_job.status.value == {"pending": "partial", "reported": "partial",
                            "query_denied": "denied", "drift": "failed"}[scenario]
                        if read_job.status.value in {"partial", "completed"}:
                            matrix = read_job.output_payload["matrix_adjudication"]
                            assert public_query.metadata["matrix_adjudication"] == matrix
                            assert (public_query.assertion_count, public_query.passed_count, public_query.failed_count) == (
                                matrix["assertion_count"], matrix["passed_count"], matrix["failed_count"])
                            assert public_query.metadata["origin_tool_job_id"] == origin.id
                        saved = await formal.store.get_run(s.item.run_id)
                        [result] = saved.results
                        failed_api = api_response_status is not None and api_response_status != 200
                        failed = failed_api or browser_expected_passed is False
                        expected_status = "failed" if failed else "passed" if browser_expected_passed is True else "blocked"
                        assert result.status == expected_status and result.attempt_id == s.attempt.id
                        if browser_harness is not None:
                            assert not await formal.store.claim_items(run_id=s.item.run_id,
                                worker_id="ui-terminal-must-not-reclaim", limit=1, lease_seconds=30,
                                now=datetime.now(timezone.utc))
                        [verification] = final.assessment_asset.verification_results
                        assert verification.status.value == ("failed" if failed else
                            "passed" if browser_expected_passed is True else "partial")
                        # One verified query refresh represents its original
                        # dispatch criterion; denied/drift queries remain separate.
                        domain_count = 1 if scenario in {"pending", "reported"} else 2
                        assert verification.assertion_count == domain_count + (1 if api_response_status is not None else 0)
                        assert verification.passed_count == (1 if api_response_status == 200 or browser_expected_passed is True else 0)
                        assert verification.failed_count == (1 if failed else 0)
                        domain_checks = [check for check in verification.metadata["checks"] if check["method"] == "server_compatibility"]
                        expected_domain = ("passed" if browser_expected_passed else "failed") if browser_expected_passed is not None else "not_run"
                        assert len(domain_checks) == domain_count and all(check["status"] == expected_domain for check in domain_checks)
                        if domain_count == 1:
                            assert domain_checks[0]["tool_job_id"] == read_job.id
                            assert {row.job_id for row in final.assessment_asset.tool_records} == {origin.id, read_job.id}
                        if api_response_status is not None:
                            [check] = [check for check in verification.metadata["checks"] if check["method"] == "deterministic"]
                            assert check["expected"] == 200 and check["actual"] == api_response_status
                            assert check["status"] == ("failed" if failed_api else "passed")
                            assert [await h.jobs.get_job(job.id) for job in native_jobs] == native_jobs
                            [observed] = read_job.output_payload["api_observations"]
                            assert observed["tool_job_id"] == native_jobs[0].id != origin.id
                            assert observed["execution_id"] == native_jobs[0].metadata["compatibility_mode_execution"]["execution_id"]
                            assert observed["artifact_id"] == queue._tasks[task.task_id].metadata["mode_calls_execution_result_artifact_id"]
                        if browser_harness is not None:
                            [observed] = read_job.output_payload["browser_observations"]
                            assert observed["tool_job_id"] == native_jobs[0].id != origin.id
                            assert observed["execution_id"] == native_jobs[0].metadata["compatibility_mode_execution"]["execution_id"]
                            assert observed["artifact_id"] == queue._tasks[task.task_id].metadata["mode_calls_execution_result_artifact_id"]
                            assert observed["checks"][0]["actual"] == (1 if browser_expected_passed else 0)
                            assert observed["checks"][1]["actual"] == "  reviewed  "
                            assert observed["checks"][2]["actual"] == {"flag": False, "zero": 0, "empty": None}
                            assert read_job.output_payload["matrix_adjudication"]["actual"] == domain_checks[0]["actual"]["actual"]
                            assert not await browser_harness.manager.usage_snapshot()
                        ledger = await s.calls.snapshot(s.binding)
                        assert len(calls) == len(sends) == ledger.reserved_calls == 3 and ledger.actual_tokens == 30
                        assert all(call.phase == "completed" for call in ledger.calls)
                        uploads = await s.calls.evidence_uploads(s.binding)
                        assert len(uploads) == 12
                        for upload in uploads:
                            raw = (await objects.read_object_uri(upload.target.storage_uri))["content"]
                            assert len(raw) == upload.target.size_bytes and hashlib.sha256(raw).hexdigest() == upload.target.sha256
                        native = final.graph_outcome.native_terminal.values["messages"]
                        assert [message.type for message in native] == ["human", "ai", "tool", "ai", "tool", "ai"]
                        assert messages_to_dict(native[:1]) == prepared[0].graph_input.framework_messages
                        assert messages_to_dict(deserialize_messages(final.state["framework_messages"])) == messages_to_dict(native)
                        for index in (1, 3):
                            assert native[index + 1].tool_call_id == native[index].tool_calls[0]["id"]
                        before = await s.calls.snapshot(s.binding), saved, await h.jobs.list_jobs(session_id=s.session.id), \
                            queue._state_path.read_bytes(), [await s.h.tasks.get(key) for key in (
                                h.task.id, dispatched.id, next_task.id)]
                        reader = ControlledCaseResultReader(s.h.tasks, approval_continuations=continuations, capabilities=caps)
                        for _ in range(2):
                            assert await waits.acknowledge_delivery(wire(p, h.task.id), capabilities=caps) == first.approval_wait_receipt
                            assert await reparks.acknowledge_delivery(delivery, capabilities=caps) == parked
                            assert await settlements.acknowledge_delivery(final_delivery, capabilities=caps,
                                controlled_case_reader=reader) == final.settlement_receipt
                        assert (await s.calls.snapshot(s.binding), await formal.store.get_run(s.item.run_id),
                            await h.jobs.list_jobs(session_id=s.session.id), queue._state_path.read_bytes(),
                            [await s.h.tasks.get(key) for key in (h.task.id, dispatched.id, next_task.id)]) == before
                        assert len(sends) == 3
                        if target_requests is not None:
                            assert target_requests == ["/reviewed"]
                        (tmp_path / "compatibility-query-outcome.json").write_text(json.dumps({
                            "transport": transport, "scenario": scenario, "native_messages": messages_to_dict(native),
                            "run": saved.model_dump(mode="json"), "origin_job": origin.model_dump(mode="json"),
                            "query_job": read_job.model_dump(mode="json"), "query": query,
                            "model_budget": ledger.model_dump(mode="json"),
                            "model_assets": [upload.target.model_dump(mode="json") for upload in uploads],
                            "runner_tasks": [task.model_dump(mode="json") for task in queue._tasks.values()],
                            "parked": parked.model_dump(mode="json"), "settlement": final.settlement_receipt.model_dump(mode="json"),
                            "verification_preparation": prepared[0].verification_preparation.model_dump(mode="json"),
                            "public_verifications": [row.model_dump(mode="json") for row in final.result_asset.verification_results],
                            "native_api_jobs": [job.model_dump(mode="json") for job in native_jobs if job.tool_key == "api-test-runner"],
                            "native_browser_jobs": [job.model_dump(mode="json") for job in native_jobs if job.tool_key == "browser-control"],
                            "browser_evidence": browser_evidence, "browser_expected_passed": browser_expected_passed,
                            "native_api_bridge": bridge, "api_response_status": api_response_status,
                            "target_requests": target_requests, "forged_checks": forged_checks,
                        }, indent=2), encoding="utf-8")
