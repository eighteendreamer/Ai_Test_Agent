"""Fixed compatibility cells receive one independent domain adjudication."""
from copy import deepcopy

import pytest

from src.modes.compatibility_testing_mode.contracts import CompatibilityCase
from src.modes.compatibility_testing_mode.result_aggregator import CompatibilityResultAggregator
from tests.test_compatibility_browser_execution import browser_plan
from tests.test_compatibility_api_execution import api_case
from src.modes.compatibility_testing_mode.contracts import CompatibilityRunnerTask, RunnerSelector
from src.application.compatibility.case_verification import verify_compatibility_case_job
from src.schemas.case_execution import AgentCaseExecutionContext
from src.application.runtime.case_action_binding import _digest
from src.application.compatibility.browser_environment import evaluate_browser_environment
from src.application.testing.browser_task_checks import evaluate_browser_task_checks
from tests.test_compatibility_browser_environment import native_environment


def browser_matrix():
    plan = browser_plan("https://example.com/fixed")
    plan.environments = plan.environments[:1]
    plan.cases = plan.cases[:2]
    tasks = [CompatibilityRunnerTask(task_id="task", environment_id=plan.environments[0].environment_id,
        case_ids=[case.case_id for case in plan.cases], runner_selector=RunnerSelector(provider="local_browser"),
        mode_calls=[])]
    native = native_environment()
    rows = [{"task_id": "task", "environment_id": tasks[0].environment_id, "case_id": case.case_id,
        **evaluate_browser_task_checks(case.browser_task, [{"index": 0, "actual": 1}]),
        **evaluate_browser_environment(plan.environments[0], native),
        "browser_environment": native.model_dump(mode="json"), "scope": "compatibility_native_browser_assertions_only",
        "execution_authority": False, "tool_job_id": "native-" + case.case_id,
        "artifact_id": "artifact", "execution_id": "execution"}
        for case in plan.cases]
    return plan, tasks, rows


def test_all_fixed_browser_cells_with_matched_environment_publish_assessed_passed():
    plan, tasks, rows = browser_matrix()
    result = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks,
        api_observations=[], browser_observations=rows)
    assert result["adjudication_status"] == "assessed"
    assert result["status"] == "passed" and result["assertion_count"] == 2
    assert result["passed_count"] == 2 and result["failed_count"] == 0
    assert result["reason"] == "native_browser_matrix_adjudicated"


@pytest.mark.parametrize("change,expected_status,expected_adjudication", [
    ("failed", "failed", "assessed"),
    ("not_run", "not_run", "not_assessed"),
    ("environment", "not_run", "not_assessed"),
    ("runner_pass_claim", "not_run", "not_assessed"),
])
def test_matrix_does_not_promote_failed_missing_or_unverifiable_cells(change, expected_status, expected_adjudication):
    plan, tasks, rows = browser_matrix()
    changed = deepcopy(rows)
    if change == "failed":
        changed[0]["status"] = "failed"
        changed[0]["passed_count"] = 0
        changed[0]["failed_count"] = 1
        changed[0]["checks"][0].update(actual=0, passed=False)
    elif change == "not_run":
        changed[0]["status"] = "not_run"
        changed[0]["checks"] = []
    elif change == "environment":
        changed[0]["environment_verified"] = False
        changed[0]["environment_status"] = "unverifiable"
    else:
        changed[0]["checks"] = [{"passed": True}]
        changed[0]["runner_passed"] = True
        changed[0]["status"] = "not_run"
    result = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks,
        api_observations=[], browser_observations=changed)
    assert result["status"] == expected_status
    assert result["adjudication_status"] == expected_adjudication


def test_api_observation_without_environment_verification_cannot_assess_matrix():
    plan = browser_plan("https://example.com/fixed")
    plan.environments = plan.environments[:1]
    plan.cases = [CompatibilityCase.model_validate(api_case("https://example.com/fixed"))]
    tasks = [CompatibilityRunnerTask(task_id="task", environment_id=plan.environments[0].environment_id,
        case_ids=[plan.cases[0].case_id], runner_selector=RunnerSelector(provider="local_browser"), mode_calls=[])]
    result = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks, browser_observations=[],
        api_observations=[{"task_id": "task", "environment_id": tasks[0].environment_id,
            "case_id": plan.cases[0].case_id, "status": "passed", "assertion_count": 2,
            "passed_count": 2, "failed_count": 0, "checks": [{"passed": True}, {"passed": True}],
            "environment_verified": False, "execution_authority": False}])
    assert result["status"] == "not_run" and result["adjudication_status"] == "not_assessed"


async def recorded_query(tmp_path):
    """Recorded ToolJobs; native page rows remain explicit unit-test fixtures."""
    from tests.test_compatibility_dispatch_result import original
    from src.application.runtime.tool_runtime_service import ToolRuntimeService
    from src.schemas.tool_runtime import ModelToolCall
    from src.registry.tools import ToolRegistry

    plan, tasks, rows = browser_matrix()
    runtime, queue, jobs, origin, _tc, read_context, arguments = await original(tmp_path, plan=plan)
    for row in rows:
        row["task_id"] = origin.output_payload["runner_queue"]["tasks"][0]["task_id"]
    tasks = list(queue._tasks.values())
    payload = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks,
        api_observations=[], browser_observations=rows)
    output = await runtime.handle(arguments, read_context)
    output.update(matrix_adjudication=payload, adjudication_status="assessed")
    tools = ToolRuntimeService(tool_job_service=jobs, compatibility_runner_service=queue)
    async def fixture_query(arguments, context):
        return output
    tools._handlers["compatibility-test-runner"] = fixture_query
    read_context.tool_job_id = ""
    result = await tools.execute(ToolRegistry().get("compatibility-test-runner"),
        ModelToolCall(id="read-call", name="compatibility-test-runner", arguments=arguments), read_context)
    job = await jobs.get_job(result.job_id)
    context = AgentCaseExecutionContext.model_validate(read_context.context_bundle["case_execution"])
    return context, plan, jobs, origin, job


@pytest.mark.asyncio
async def test_formal_case_check_consumes_only_a_query_job_matrix_adjudication(tmp_path):
    context, plan, _jobs, origin, job = await recorded_query(tmp_path)
    check = verify_compatibility_case_job(context, context.steps[0], plan, job, origin_job=origin)
    assert check["status"] == "passed" and check["reason"] == "native_browser_matrix_adjudicated"


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["not-query", "missing-origin", "origin-id", "dispatch-id", "binding", "selection",
    "output-checkpoint", "query-status", "query-authority", "cell-task"])
async def test_assessed_matrix_requires_the_original_query_and_dispatch_source(tmp_path, drift):
    from src.application.runtime.tool_job_service import ToolJobService
    context, plan, _jobs, origin, job = await recorded_query(tmp_path)
    if drift == "not-query":
        job.input_payload["action"] = "execute_approved_plan"
    elif drift == "missing-origin":
        origin = None
    elif drift == "origin-id":
        job.output_payload["origin_tool_job_id"] = "other"
    elif drift == "dispatch-id":
        job.output_payload["dispatch_id"] = "other"
    elif drift == "binding":
        job.metadata["case_action_binding"]["attempt_id"] = "other"
    elif drift == "selection":
        context.steps[0].content_json["selected_case_ids"] = [plan.cases[0].case_id]
    elif drift == "output-checkpoint":
        job.metadata.pop("tool_output_observation")
    elif drift == "query-status":
        job.status = "failed"
    elif drift == "query-authority":
        job.output_payload["execution_authority"] = True
    else:
        for cell in job.output_payload["matrix_adjudication"]["cells"]:
            cell["task_id"] = "different-task"
            cell["components"]["browser"]["task_id"] = "different-task"
        job.output_payload["matrix_adjudication"]["actual"] = deepcopy(job.output_payload["matrix_adjudication"]["cells"])
    if drift != "output-checkpoint":
        job.metadata["tool_output_observation"]["output_hash"] = ToolJobService._output_hash(job.output_payload)
    with pytest.raises(ValueError, match="Original compatibility matrix"):
        verify_compatibility_case_job(context, context.steps[0], plan, job, origin_job=origin)


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["complete", "steps", "transaction"])
@pytest.mark.parametrize("extra_dispatch", [False, True])
async def test_valid_query_cannot_hide_another_owned_unassessed_dispatch(tmp_path, entry, extra_dispatch):
    from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService
    from src.schemas.tool_runtime import ToolExecutionRecord
    from src.registry.tools import ToolRegistry
    context, plan, jobs, origin, query = await recorded_query(tmp_path)
    originals = [origin, query]
    if extra_dispatch:
        other = await jobs.create_job(ToolRegistry().get("compatibility-test-runner"), "other-dispatch-call",
            origin.session_id, origin.turn_id, origin.trace_id, origin.input_payload,
            metadata={key: value for key, value in origin.metadata.items() if key != "tool_output_observation"})
        await jobs.mark_running(other)
        output = deepcopy(origin.output_payload)
        output["dispatch_plan"]["dispatch_id"] = "another-owned-dispatch"
        await jobs.observe_output(other.id, status="partial", output_payload=output)
        other = await jobs.mark_partial(other.id, summary="Independent unassessed dispatch", output_payload=output)
        originals.append(other)
    records = [ToolExecutionRecord(call_id=job.call_id, job_id=job.id, tool_key=job.tool_key,
        tool_name=job.tool_name, status=job.status.value, summary=job.summary, trace_id=job.trace_id)
        for job in originals]
    receipt = {"schema_version": 1, "steps": [{"item_key": "target", "status": "passed",
        "summary": "Controlled matrix receipt", "checks": []}]}
    service = AgentCaseAssessmentService(jobs)
    kwargs = dict(context=context, receipt=receipt, session_id="session", turn_id="turn",
        attempt_id="attempt", model_key="controlled")
    if entry == "steps":
        outcome = await service.assess_steps(**kwargs, tool_records=records, requested_item_keys=["target"])
        status = outcome.results["target"]["status"]
    elif entry == "transaction":
        outcome = service.assess_from_evidence(**kwargs, jobs={job.call_id: await jobs.get_job_detail(job.id)
            for job in originals}, inventory=[], lease_token="lease")
        status = outcome.completion.status
    else:
        outcome = await service.assess(**kwargs, tool_records=records, lease_token="lease")
        status = outcome.completion.status
    assert status == ("blocked" if extra_dispatch else "passed")
    checks = outcome.verification_results[0].metadata["checks"]
    assert len(checks) == (2 if extra_dispatch else 1)
    assert checks[0]["status"] == "passed"
    if extra_dispatch:
        assert checks[1]["status"] == "not_run" and checks[1]["tool_job_id"] == other.id
    else:
        from src.application.compatibility.case_verification import validate_compatibility_case_check
        from src.application.documents.requirement_execution_checks import body_checks
        from src.schemas.run_management import TestCaseResultRecord
        from datetime import datetime, timezone
        validate_compatibility_case_check(checks[0])
        if entry != "steps":
            result = TestCaseResultRecord(id="result", run_id=context.run_id, run_item_id=context.run_item_id,
                attempt_id="attempt", attempt_no=1, case_id="case", case_version_id="version",
                created_at=datetime.now(timezone.utc), payload_hash="a" * 64,
                **outcome.completion.model_dump(exclude={"lease_token"}))
            assert list(body_checks(result, "target", context.project_id).values()) == checks
            assert {ref.evidence_id for ref in result.evidence_refs if ref.evidence_type == "tool_job"} == {
                origin.id, query.id}


@pytest.mark.parametrize("missing", ["case", "environment"])
def test_selected_matrix_coverage_is_not_inferred_from_the_returned_tasks(missing):
    plan, tasks, rows = browser_matrix()
    if missing == "case":
        tasks[0].case_ids = tasks[0].case_ids[:1]
        rows = rows[:1]
    else:
        plan.environments.append(plan.environments[0].model_copy(update={
            "environment_id": "unavailable-original", "availability": "missing_runner"}))
    actual = CompatibilityResultAggregator.adjudicate_matrix(
        plan=plan, tasks=tasks, browser_observations=rows, api_observations=[])
    assert actual["adjudication_status"] == "not_assessed"
    assert actual["status"] == "not_run"


def test_explicit_frozen_subset_excludes_only_the_declared_unselected_environment():
    plan, tasks, rows = browser_matrix()
    selected_environment_ids = [plan.environments[0].environment_id]
    plan.environments.append(plan.environments[0].model_copy(update={
        "environment_id": "unselected-unavailable", "availability": "missing_runner"}))
    actual = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks,
        browser_observations=rows, selected_environment_ids=selected_environment_ids)
    assert actual["adjudication_status"] == "assessed"
    assert actual["selected_environment_ids"] == selected_environment_ids


def test_browser_success_cannot_omit_the_same_cells_fixed_api_requirements():
    plan, tasks, rows = browser_matrix()
    api = CompatibilityCase.model_validate(api_case("https://example.com/fixed")).api_task
    plan.cases[0].api_task = api
    plan.cases[0].assertions = [item.description for item in api.assertions] + plan.cases[0].assertions
    actual = CompatibilityResultAggregator.adjudicate_matrix(
        plan=plan, tasks=tasks, browser_observations=rows, api_observations=[])
    assert actual["adjudication_status"] == "not_assessed"


@pytest.mark.parametrize("drift", ["zero", "boolean-count", "negative", "extra-observation", "false-check",
    "missing-actual", "environment-acquisition", "environment-false-claim"])
def test_matrix_rejects_inconsistent_native_observation_material(drift):
    plan, tasks, rows = browser_matrix()
    if drift == "zero":
        rows[0].update(assertion_count=0, passed_count=0, failed_count=0, checks=[])
    elif drift == "boolean-count":
        rows[0]["assertion_count"] = True
    elif drift == "negative":
        rows[0]["passed_count"] = -1
    elif drift == "extra-observation":
        rows.append({**rows[0], "case_id": "not-selected"})
    elif drift == "false-check":
        rows[0]["checks"][0]["passed"] = False
    elif drift == "missing-actual":
        rows[0]["checks"][0].pop("actual")
    elif drift == "environment-acquisition":
        rows[0]["browser_environment"].pop("acquisition")
    else:
        rows[0]["browser_environment"]["browser_type"] = "firefox"
    with pytest.raises(ValueError, match="matrix|Matrix"):
        CompatibilityResultAggregator.adjudicate_matrix(
            plan=plan, tasks=tasks, browser_observations=rows, api_observations=[])


@pytest.mark.parametrize("drift", ["cell", "expected-path", "top-hash", "call-id"])
def test_stored_assessed_check_does_not_bypass_its_original_contract(drift):
    from src.application.compatibility.case_verification import validate_compatibility_case_check
    plan, tasks, rows = browser_matrix()
    matrix = CompatibilityResultAggregator.adjudicate_matrix(
        plan=plan, tasks=tasks, browser_observations=rows, api_observations=[])
    check = {"method": "server_compatibility", "name": "fixed", "expected": plan.model_dump(mode="json"),
        "expected_path_tokens": ["compatibility_plan"], "plan_sha256": _digest(plan.model_dump(mode="json")),
        "actual": matrix, "status": "passed", "reason": matrix["reason"], "tool_job_id": "query",
        "origin_tool_job_id": "origin", "dispatch_id": "dispatch",
        "selected_case_ids": [case.case_id for case in plan.cases],
        "selected_environment_ids": [env.environment_id for env in plan.environments],
        "observations": [{"call_id": "call", "output_path_tokens": ["matrix_adjudication"]}]}
    if drift == "cell":
        matrix["cells"] = [{"status": "passed"}]
    elif drift == "expected-path":
        check["expected_path_tokens"] = ["unrelated"]
    elif drift == "top-hash":
        check["plan_sha256"] = "0" * 64
    else:
        check["observations"][0]["call_id"] = ""
    with pytest.raises(ValueError, match="Stored compatibility matrix check"):
        validate_compatibility_case_check(check)


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", [None, "origin", "query-action", "selection", "matrix", "missing-origin-ref"])
async def test_requirement_reader_rebuilds_the_same_query_projection(tmp_path, drift):
    from types import SimpleNamespace
    from src.runtime.postgres_requirement_execution_store import PostgresRequirementExecutionStore
    from src.schemas.run_management import RunEvidenceRef
    from src.application.runtime.tool_job_service import ToolJobService
    context, plan, _jobs, origin, query = await recorded_query(tmp_path)
    check = verify_compatibility_case_job(context, context.steps[0], plan, query, origin_job=origin)
    fixed_content = deepcopy(context.steps[0].content_json)
    result = SimpleNamespace(run_id=context.run_id, run_item_id=context.run_item_id, attempt_id="attempt",
        actual={"verification_results": [{"id": "verification", "session_id": query.session_id, "turn_id": query.turn_id}]},
        evidence_refs=[RunEvidenceRef(evidence_type="tool_job", evidence_id=job.id,
            metadata={"call_id": job.call_id}) for job in (origin, query)])
    if drift == "origin":
        origin.metadata["case_action_binding"]["context_sha256"] = "0" * 64
    elif drift == "query-action":
        query.input_payload["action"] = "execute"
    elif drift == "selection":
        fixed_content["selected_case_ids"] = [plan.cases[0].case_id]
    elif drift == "matrix":
        query.output_payload["matrix_adjudication"]["passed_count"] = 999
        query.metadata["tool_output_observation"]["output_hash"] = ToolJobService._output_hash(query.output_payload)
    elif drift == "missing-origin-ref":
        result.evidence_refs = result.evidence_refs[1:]
    class Cursor:
        def execute(self, statement, arguments):
            self.identity = arguments[0]
        def fetchone(self):
            return {job.id: job.model_dump(mode="python") for job in (origin, query)}.get(self.identity)
    store = object.__new__(PostgresRequirementExecutionStore)
    store._jobs = "unit_fixture_jobs"
    args = (Cursor(), context.project_id, result, "verification", check)
    if drift is not None:
        with pytest.raises(ValueError):
            store._tools(*args, fixed=SimpleNamespace(business_content=lambda: fixed_content))
    else:
        sources = store._tools(*args, fixed=SimpleNamespace(business_content=lambda: fixed_content))
        assert [row["job_id"] for row in sources] == [origin.id, query.id]
