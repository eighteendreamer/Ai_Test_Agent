"""Regression of the real f651 queued matrix / echoed input false pass."""
from copy import deepcopy
from datetime import datetime, timezone

import pytest

from src.application.compatibility.case_verification import frozen_compatibility_plan, validate_compatibility_case_check
from src.application.documents.requirement_execution_checks import body_checks
from src.application.runtime.case_action_binding import bind_case_action
from src.application.runtime.tool_job_service import ToolJobService
from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService
from src.registry.tools import ToolRegistry
from src.runtime.postgres_requirement_execution_store import PostgresRequirementExecutionStore
from src.runtime.tool_job_store import InMemoryToolJobStore
from src.schemas.case_execution import AgentCaseExecutionContext, CaseExecutionStep
from src.schemas.case_planning import FormalCasePlanItem, PreparationPlanItem
from src.schemas.run_management import TestCaseResultRecord as Result
from src.schemas.tool_runtime import ToolExecutionRecord
from tests.test_compatibility_frozen_plan import matrix_plan


async def source(phase="case", terminal=False, plan=None, prepare_only=False, fixed_selection=None):
    plan = plan or matrix_plan()
    fixed = {"compatibility_plan": plan.model_dump(mode="json"), **(fixed_selection or {})}
    item = (FormalCasePlanItem if phase == "case" else PreparationPlanItem)(
        key="target", kind="target" if phase == "case" else "prepare",
        reason="Original frozen matrix", evidence_ids=["case:source"],
        **({"case_id": "case", "case_version_id": "version"} if phase == "case" else {"instructions": fixed}))
    context = AgentCaseExecutionContext(project_id="project", run_id="run", run_item_id="item", plan_id="plan",
        target_key="target", objective="Require actual matrix adjudication", action_binding_protocol="case-action-binding-v1",
        steps=[CaseExecutionStep(item=item, phase=phase, content_json=fixed if phase == "case" else None)])
    arguments = {"action": "execute_approved_plan", "plan": plan.model_dump(mode="json"),
        "_case_action": {"item_key": "target"}, **(fixed_selection or {})}
    binding = bind_case_action(bundle={**context.runtime_context(), "attempt_id": "attempt", "case_execution_managed": True},
        arguments=arguments, session_id="session", turn_id="turn")
    jobs = ToolJobService(InMemoryToolJobStore())
    await jobs.initialize()
    job = await jobs.create_job(ToolRegistry().get("compatibility-test-runner"), "call", "session", "turn", "trace",
        arguments, metadata={**{k: getattr(context, k) for k in ("project_id", "run_id", "run_item_id")},
            "attempt_id": "attempt", "case_action_binding": binding.model_dump(mode="json")})
    if prepare_only:
        return context, jobs, job, None, None
    job = await (jobs.mark_completed if terminal else jobs.mark_partial)(job.id,
        summary="Echoed input; no Runner matrix adjudicator",
        output_payload={"plan": plan.model_dump(mode="json"), "phase": "completed" if terminal else "dispatching",
            "status": "completed" if terminal else "partial", "passed": True})
    record = ToolExecutionRecord(call_id=job.call_id, job_id=job.id, tool_key=job.tool_key, tool_name=job.tool_name,
        status=job.status.value, summary=job.summary, trace_id=job.trace_id, output={"passed": True})
    receipt = {"schema_version": 1, "steps": [{"item_key": "target", "status": "passed", "summary": "Model passed",
        "checks": [{"name": "Static echo", "operator": "equals",
            "expected_path_tokens": ["compatibility_plan", "product", "entrypoint"],
            "observations": [{"call_id": job.call_id, "output_path_tokens": ["plan", "product", "entrypoint"]}]}]}]}
    return context, jobs, job, record, receipt


async def assess(values, entry="complete"):
    context, jobs, job, record, receipt = values
    service = AgentCaseAssessmentService(jobs)
    kwargs = dict(context=context, receipt=receipt, session_id="session", turn_id="turn",
        attempt_id="attempt", model_key="controlled")
    if entry == "transaction":
        return service.assess_from_evidence(**kwargs, jobs={job.call_id: await jobs.get_job_detail(job.id)},
            inventory=[], lease_token="lease")
    if entry == "steps":
        return await service.assess_steps(**kwargs, tool_records=[record], requested_item_keys=["target"])
    return await service.assess(**kwargs, tool_records=[record], lease_token="lease")


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["complete", "steps", "transaction"])
@pytest.mark.parametrize("phase", ["case", "before", "after"])
async def test_all_shared_assessment_entries_require_the_matrix_domain_verdict(entry, phase):
    values = await source(phase)
    before = deepcopy(values[0]), deepcopy(values[2]), deepcopy(values[4])
    outcome = await assess(values, entry)
    assert (outcome.results["target"]["status"] if entry == "steps" else outcome.completion.status) == "blocked"
    [verification] = outcome.verification_results
    assert verification.status.value == "partial"
    assert (verification.assertion_count, verification.passed_count, verification.failed_count) == (2, 1, 0)
    [check] = [c for c in verification.metadata["checks"] if c["method"] == "server_compatibility"]
    assert check["reason"] == "runner_matrix_not_assessed" and check["status"] == "not_run"
    validate_compatibility_case_check(check)
    assert (values[0], values[2], values[4]) == before


@pytest.mark.asyncio
async def test_completed_job_and_reported_boolean_cannot_invent_a_domain_adjudicator():
    outcome = await assess(await source(terminal=True))
    assert outcome.completion.status == "blocked"
    assert outcome.verification_results[0].metadata["checks"][-1]["actual"] is None


@pytest.mark.asyncio
async def test_pending_server_criterion_round_trips_and_cannot_become_requirement_evidence():
    values = await source()
    outcome = await assess(values)
    context = values[0]
    result = Result(id="result", run_id="run", run_item_id="item", attempt_id="attempt", attempt_no=1,
        case_id="case", case_version_id="version", created_at=datetime.now(timezone.utc), payload_hash="a"*64,
        **outcome.completion.model_dump(exclude={"lease_token"}))
    checks = body_checks(result, "target", context.project_id)
    [pending] = [check for check in checks.values() if check["method"] == "server_compatibility"]
    assert pending == outcome.verification_results[0].metadata["checks"][-1]
    store = object.__new__(PostgresRequirementExecutionStore)
    with pytest.raises(ValueError, match="兼容矩阵尚无已核验Runner裁决"):
        store._tools(None, "project", result, outcome.verification_results[0].id, pending, fixed=None)
    for change in ({"status": "passed"}, {"actual": True}, {"plan_sha256": "0"*64},
                   {"reason": "passed"}, {"expected_path_tokens": ["plan"]}, {"tool_job_id": ""},
                   {"observations": [{"call_id": "call", "output_path_tokens": ["plan"]}]}):
        with pytest.raises(ValueError, match="Stored compatibility matrix check"):
            validate_compatibility_case_check({**deepcopy(pending), **change})


@pytest.mark.asyncio
async def test_model_cannot_omit_the_owned_dispatch_from_its_checks():
    values = await source()
    values[-1]["steps"][0]["checks"] = []
    outcome = await assess(values)
    assert outcome.completion.status == "blocked"
    [verification] = outcome.verification_results
    assert verification.status.value == "partial" and verification.assertion_count == 1
    assert verification.passed_count == verification.failed_count == 0
    assert verification.metadata["checks"][0]["status"] == "not_run"
    assert verification.metadata["checks"][0]["tool_job_id"] == values[2].id


@pytest.mark.asyncio
async def test_missing_tool_evidence_cannot_remove_the_frozen_requirement():
    values = await source()
    values[-1]["steps"][0]["checks"] = []
    context, jobs, _job, _record, receipt = values
    outcome = await AgentCaseAssessmentService(jobs).assess(context=context, receipt=receipt,
        tool_records=[], session_id="session", turn_id="turn", attempt_id="attempt", model_key="controlled", lease_token="lease")
    assert outcome.completion.status == "blocked"
    [check] = outcome.verification_results[0].metadata["checks"]
    assert check["observations"] == [] and "tool_job_id" not in check
    validate_compatibility_case_check(check)


@pytest.mark.asyncio
async def test_invalid_native_criterion_does_not_fall_through_to_generic_checks():
    context, *_ = await source()
    step = context.steps[0].model_copy(deep=True)
    step.content_json["compatibility_plan"] = None
    with pytest.raises(ValueError, match="Frozen compatibility matrix is invalid"):
        frozen_compatibility_plan(step)
    step.content_json.pop("compatibility_plan")
    assert frozen_compatibility_plan(step) is None
