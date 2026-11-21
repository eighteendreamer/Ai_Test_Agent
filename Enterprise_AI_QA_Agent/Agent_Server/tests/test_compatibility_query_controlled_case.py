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
from src.application.runtime.tool_job_service import ToolJobService
from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
from src.runtime.controlled_case_approval_repark import ControlledCaseApprovalReparks
from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
from src.runtime.controlled_case_assessment import ControlledCaseAssessments
from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
from src.runtime.controlled_case_settlement import ControlledCaseSettlements
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.framework_model_call import FrameworkModelBudget
from src.schemas.session import ApprovalDecisionRequest
from tests.test_compatibility_controlled_case import (
    KEY, pytestmark, harness, reviewed_domain, formal_harness, formal_source,
    compatibility_case, matrix_plan, scoped_storage, compatibility_ports, prepare_compatibility_input,
    execution, wire, TRANSPORTS, _config, _provider,
    compatibility_tool_reply, compatibility_tool_outputs, compatibility_text_reply,
)
from tests.test_compatibility_runner_service import _Settings
from tests.test_controlled_case_approval_generation import generation_caps


def query_replies(transport, arguments, scenario, *, api_response_status=None, browser_cells=None):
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
                    "assessed" if browser_cells is not None else "not_assessed")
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
        if browser_cells is not None:
            observations = output["output"]["browser_observations"]
            assert len(observations) == len(browser_cells)
            assert {(row["environment_id"], row["case_id"]) for row in observations} == set(browser_cells)
            for row in observations:
                passed = browser_cells[row["environment_id"], row["case_id"]]
                assert row["status"] == ("passed" if passed else "failed")
                assert row["assertion_count"] == 3
                assert row["passed_count"] == (3 if passed else 2)
                assert row["failed_count"] == (0 if passed else 1)
                assert row["environment_verified"] is True and row["execution_authority"] is False
        return compatibility_text_reply(transport, json.dumps({"schema_version": 1, "steps": [
            {"item_key": "target", "status": "passed", "summary": "Model claims pass after reading Runner observations.",
                "checks": checks, "outputs": {}}]}))
    return respond, calls, query


async def deliver_original_tasks(h, queue, tasks, *, execute_api=False, execute_browser=False,
        forged_checks=False, before_browser_task=None):
    """One original register/poll/report path for every frozen environment."""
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
            selectors = [task.runner_selector for task in tasks]
            capabilities = sorted({capability for selector in selectors for capability in selector["capabilities"]})
            versions = {selector["browser"]: selector["browser_version"] for selector in selectors
                if selector.get("browser") and selector.get("browser_version")}
            r = await client.post("/api/v1/compatibility/runners/register", json={
                "runner_id": "controlled-runner", "capabilities": capabilities, "max_parallel": len(tasks),
                "metadata": {"assignment_fencing_version": 1, "browser_versions": versions}})
            assert r.status_code == 200
            poll = await client.post("/api/v1/compatibility/runners/controlled-runner/tasks/poll",
                params={"limit": len(tasks)})
            assert poll.status_code == 200
            claimed = poll.json()["tasks"]
            assert len(claimed) == len(tasks) and {row["task_id"] for row in claimed} == {task.task_id for task in tasks}
            bridges = {}
            by_id = {task.task_id: task for task in tasks}
            for row in claimed:
                task = by_id[row["task_id"]]
                endpoint = f"/api/v1/compatibility/runners/controlled-runner/tasks/{task.task_id}"
                assignment = {"assignment_id": row["metadata"]["assignment_id"]}
                if execute_api or execute_browser:
                    if before_browser_task is not None:
                        before_browser_task(task.environment_id)
                    r = await client.post(f"{endpoint}/mode-calls/execute", params=assignment)
                    assert r.status_code == 200, r.text
                    bridges[task.task_id] = r.json()
                    assert len(bridges[task.task_id]["mode_call_results"]) == len(task.mode_calls)
                r = await client.post(f"{endpoint}/report",
                    json={**assignment, "status": "completed",
                        "result": {"passed": True, "summary": "Controlled report without environment adjudication"}})
                assert r.status_code == 200, r.text
            return bridges
    finally:
        h.tools._handlers["api-test-runner"] = native


async def read_browser_evidence(browser_harness, objects, fresh_jobs, native_job, origin, task, passed):
    from tests.test_live_browser_leases import cleanup_original

    assert native_job.status.value == "completed", native_job.output_payload
    raw = native_job.output_payload["task_result"]
    assert raw["status"] == ("passed" if passed else "failed")
    allocation_id = raw["browser_environment"]["allocation"]["allocation_id"]
    [allocation] = (await browser_harness.allocations.get_many([allocation_id],
        namespace=browser_harness.prefix)).values()
    assert allocation["process_scope"]["state"] == "closed"
    assert allocation["process_scope"]["closure"]["active_processes"] == 0
    for field in ("project_id", "run_id", "run_item_id", "attempt_id"):
        assert allocation["lease_record"][field] == native_job.metadata[field]
    assert native_job.session_id == origin.session_id
    assert native_job.turn_id == task.dispatch_id != origin.turn_id
    cleanup = cleanup_original(browser_harness, "task_cleanup_" + allocation["lease_record"]["lease_token"])
    assert cleanup["status"] == "completed"
    materials = []
    artifacts = await fresh_jobs.list_artifacts(tool_job_id=native_job.id)
    assert len(artifacts) == native_job.artifact_count == 6
    for artifact in artifacts:
        assert artifact.path.startswith("rustfs://")
        content = (await objects.read_object_uri(artifact.path))["content"]
        assert content
        if artifact.artifact_type == "screenshot":
            assert content.startswith(b"\x89PNG\r\n\x1a\n")
        elif artifact.artifact_type == "html":
            expected_counter = "1" if passed else "0"
            assert f'id="count">{expected_counter}</span>' in content.decode("utf-8")
        materials.append({"id": artifact.id, "uri": artifact.path,
            "type": artifact.artifact_type, "size_bytes": len(content),
            "sha256": hashlib.sha256(content).hexdigest()})
    fresh_jobs._output_observation(native_job)
    return {"allocation_id": allocation_id, "lease_record": allocation["lease_record"],
        "allocation_scope": allocation["process_scope"], "cleanup_original": cleanup, "artifacts": materials}


@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("scenario", ["pending", "reported", "query_denied", "drift"])
async def test_native_second_query_reuses_original_dispatch_and_approval_generation(
        formal_harness, tmp_path, transport, scenario):
    await run_native_query(formal_harness, tmp_path, transport, scenario)


async def run_native_query(h0, tmp_path, transport, scenario, *, plan=None, api_response_status=None,
        target_requests=None, forged_checks=False, browser_harness=None, browser_expected_passed=None,
        formal_context=None, browser_cells=None, before_browser_task=None, model_budget_version=2):
    plan = plan or matrix_plan()
    if browser_cells is None and browser_expected_passed is not None:
        browser_cells = {("chrome", "launch"): browser_expected_passed}
    if browser_cells is not None:
        assert browser_cells
        browser_expected_passed = all(browser_cells.values())
    expected_requests = ["/reviewed"] * (len(browser_cells) if browser_cells is not None else 1)
    queue = CompatibilityRunnerService(settings=_Settings(tmp_path / "runner"))
    patterns = ("framework-models/*", *(("*/*/browser-control/*",) if browser_harness is not None else ()))
    async with scoped_storage(tmp_path, object_patterns=patterns) as (objects, _admin, _bucket):
        h0.settings.storage = objects._settings.storage.model_copy(deep=True)
        async with (formal_context or compatibility_case(h0, plan)) as formal:
            fixed = next(step.content_json for step in formal.context.steps if step.item.key == "target")
            selection = {key: fixed[key] for key in ("selected_case_ids", "selected_environment_ids") if key in fixed}
            arguments = {"action": "execute_approved_plan", "plan": plan.model_dump(mode="json"),
                **selection, "_case_action": {"item_key": "target"}}
            respond, calls, query = query_replies(transport, arguments, scenario, api_response_status=api_response_status,
                browser_cells=browser_cells)
            with _provider(transport, response_factory=respond) as (url, sends):
                configuration = _config(transport, url)
                async with formal_source(h0, formal, configuration) as s:
                    s.budget = FrameworkModelBudget.model_validate({
                        **s.budget.model_dump(mode="json"), "schema_version": model_budget_version})
                    prepared = []
                    async def prepare_input(models):
                        prepared.append(await prepare_compatibility_input(s, tmp_path, models))
                        return prepared[-1]
                    caps = replace(generation_caps(), controlled_case_approval_finalization_available=True,
                        controlled_case_approval_assessment_available=True, controlled_case_approval_settlement_available=True)
                    async with execution(s, configuration, prepare_input=prepare_input, claim_capabilities=caps) as h, \
                            compatibility_ports(h, objects, formal.env.projects, queue):
                        frozen_budget = await s.calls.snapshot(s.binding)
                        assert frozen_budget.policy == s.budget and frozen_budget.calls == []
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
                        tasks = await queue.read_dispatch_snapshot(origin.output_payload["dispatch_plan"]["dispatch_id"])
                        assert tasks and all(task.status == "queued" and task.result == {} for task in tasks)
                        assert (await formal.store.get_run(s.item.run_id)).results == []
                        if target_requests is not None:
                            assert target_requests == []
                        parked_original = await s.h.tasks.get(dispatched.id), await h.jobs.get_job(origin.id)
                        native_jobs, bridges, browser_evidence_by_job = [], {}, {}
                        if scenario == "reported":
                            bridges = await deliver_original_tasks(h, queue, tasks,
                                execute_api=api_response_status is not None, forged_checks=forged_checks,
                                execute_browser=browser_harness is not None, before_browser_task=before_browser_task)
                            if bridges:
                                assert target_requests == expected_requests
                                fresh_jobs = ToolJobService(PostgresToolJobStore(h.settings))
                                for task in tasks:
                                    bridge = bridges[task.task_id]
                                    for index, row in enumerate(bridge["mode_call_results"]):
                                        native_job = await h.jobs.get_job(row["job_id"])
                                        native_jobs.append(native_job)
                                        assert await fresh_jobs.get_job(native_job.id) == native_job
                                        assert native_job.input_payload == task.mode_calls[index]["arguments"]
                                        assert native_job.metadata["compatibility_mode_execution"]["task_id"] == task.task_id
                                        assert native_job.metadata["compatibility_mode_call_index"] == index
                                        if api_response_status is not None:
                                            assert native_job.output_payload["task_result"]["response_status"] == api_response_status
                                        if browser_harness is not None:
                                            [case_id] = native_job.input_payload["compatibility_case_ids"]
                                            browser_evidence_by_job[native_job.id] = await read_browser_evidence(
                                                browser_harness, objects, fresh_jobs, native_job, origin, task,
                                                browser_cells[task.environment_id, case_id])
                                assert len({job.id for job in native_jobs}) == len(native_jobs)
                                if browser_harness is not None:
                                    (tmp_path / "native-browser-before-query.json").write_text(json.dumps({
                                        "jobs": [job.model_dump(mode="json") for job in native_jobs],
                                        "bridges": bridges, "browser_evidence_by_job": browser_evidence_by_job,
                                    }, indent=2), encoding="utf-8")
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
                            [api_task] = tasks
                            assert observed["artifact_id"] == queue._tasks[api_task.task_id].metadata["mode_calls_execution_result_artifact_id"]
                        if browser_harness is not None:
                            assert [await h.jobs.get_job(job.id) for job in native_jobs] == native_jobs
                            by_id = {job.id: job for job in native_jobs}
                            observations = read_job.output_payload["browser_observations"]
                            assert len(observations) == len(browser_cells) == len(by_id)
                            assert {row["tool_job_id"] for row in observations} == set(by_id)
                            for observed in observations:
                                key = observed["environment_id"], observed["case_id"]
                                job = by_id[observed["tool_job_id"]]
                                reference = job.metadata["compatibility_mode_execution"]
                                assert job.id != origin.id and observed["execution_id"] == reference["execution_id"]
                                assert observed["task_id"] == reference["task_id"]
                                task = queue._tasks[reference["task_id"]]
                                assert observed["artifact_id"] == task.metadata["mode_calls_execution_result_artifact_id"]
                                assert observed["checks"][0]["actual"] == (1 if browser_cells[key] else 0)
                                assert observed["checks"][1]["actual"] == job.input_payload["task"]["assertions"][1]["expected"]
                                assert observed["checks"][2]["actual"] == {"flag": False, "zero": 0, "empty": None}
                            assert read_job.output_payload["matrix_adjudication"]["actual"] == domain_checks[0]["actual"]["actual"]
                            assert not await browser_harness.manager.usage_snapshot()
                        ledger = await s.calls.snapshot(s.binding)
                        assert ledger.policy == frozen_budget.policy
                        assert len(calls) == len(sends) == ledger.reserved_calls == 3 and ledger.actual_tokens == 30
                        assert all(call.phase == "completed" for call in ledger.calls)
                        uploads = await s.calls.evidence_uploads(s.binding)
                        assert len(uploads) == 12
                        request_archives = {}
                        for upload in uploads:
                            raw = (await objects.read_object_uri(upload.target.storage_uri))["content"]
                            assert len(raw) == upload.target.size_bytes and hashlib.sha256(raw).hexdigest() == upload.target.sha256
                            if upload.stage == "request":
                                assert upload.intent.attempt_id not in request_archives
                                request_archives[upload.intent.attempt_id] = raw
                        budget_requests = []
                        for call in ledger.calls:
                            archive = request_archives[call.intent.attempt_id]
                            assert hashlib.sha256(archive).hexdigest() == call.intent.request_sha256
                            estimated_input = len(archive) + 1024
                            tool_artifact_count = 0
                            if model_budget_version == 3:
                                envelope = json.loads(archive)
                                for message in envelope["messages"]:
                                    if message["type"] == "tool" and message["data"].get("artifact") is not None:
                                        assert "enterprise_qa_tool_projection" in message["data"]["artifact"]
                                        tool_artifact_count += 1
                                        message["data"]["artifact"] = None
                                estimated_input = len(json.dumps(envelope, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":"), allow_nan=False).encode("utf-8")) + 1024
                            assert call.intent.reserved_input_tokens == estimated_input
                            budget_requests.append({"archive_bytes": len(archive),
                                "archive_sha256": call.intent.request_sha256,
                                "archived_tool_count": tool_artifact_count,
                                "reserved_input_tokens": estimated_input})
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
                            assert target_requests == expected_requests
                        (tmp_path / "compatibility-query-outcome.json").write_text(json.dumps({
                            "transport": transport, "scenario": scenario, "native_messages": messages_to_dict(native),
                            "run": saved.model_dump(mode="json"), "origin_job": origin.model_dump(mode="json"),
                            "query_job": read_job.model_dump(mode="json"), "query": query,
                            "model_budget": ledger.model_dump(mode="json"), "budget_requests": budget_requests,
                            "model_assets": [upload.target.model_dump(mode="json") for upload in uploads],
                            "runner_tasks": [task.model_dump(mode="json") for task in queue._tasks.values()],
                            "parked": parked.model_dump(mode="json"), "settlement": final.settlement_receipt.model_dump(mode="json"),
                            "verification_preparation": prepared[0].verification_preparation.model_dump(mode="json"),
                            "public_verifications": [row.model_dump(mode="json") for row in final.result_asset.verification_results],
                            "native_api_jobs": [job.model_dump(mode="json") for job in native_jobs if job.tool_key == "api-test-runner"],
                            "native_browser_jobs": [job.model_dump(mode="json") for job in native_jobs if job.tool_key == "browser-control"],
                            "browser_evidence_by_job": browser_evidence_by_job,
                            "browser_evidence": next(iter(browser_evidence_by_job.values())) if len(browser_evidence_by_job) == 1 else None,
                            "browser_expected_passed": browser_expected_passed,
                            "native_bridges": bridges,
                            "native_api_bridge": next(iter(bridges.values())) if len(bridges) == 1 else None,
                            "api_response_status": api_response_status,
                            "target_requests": target_requests, "forged_checks": forged_checks,
                        }, indent=2), encoding="utf-8")
