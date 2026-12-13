"""Assessment fault variants of the preserved real §490 Worker measurement."""
from copy import deepcopy

import pytest

from src.application.performance.ai_stream_load import AIStreamLoadStage, resolve_ai_stream_load_plan
from src.application.runtime.case_action_binding import bind_case_action, business_arguments
from src.application.runtime.tool_job_service import ToolJobService
from src.application.test_runs.agent_case_assessment import AgentCaseAssessmentService
from src.runtime.tool_job_store import InMemoryToolJobStore
from src.schemas.case_execution import AgentCaseExecutionContext, CaseExecutionStep
from src.schemas.case_planning import FormalCasePlanItem
from src.schemas.tool_job import ToolJobStatus
from src.schemas.tool_runtime import ToolExecutionRecord
from src.application.performance.engine_adapter import RawMetrics
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser
from tests.test_ai_stream_history import original_job
from tests.test_ai_stream_sla import criteria, frozen, measurement


async def source(*, sla=None, document=None):
    if document is None:
        document = measurement(sla or criteria(max_ttft_p95_ms=0))
    load = document["raw_metrics"]["raw_data"]["ai_stream_load_v1"]
    plan = frozen(sla=load["sla"]).model_copy(update={
        "stages": tuple(AIStreamLoadStage(concurrency=row["concurrency"], requests=row["planned_requests"])
            for row in load["stages"])})
    fixed = document["case_source"]
    context = AgentCaseExecutionContext(**{name: fixed[name] for name in ("project_id", "run_id", "run_item_id", "plan_id")},
        target_key="target", objective="Assess original frozen SLA", action_binding_protocol="case-action-binding-v1",
        steps=[CaseExecutionStep(item=FormalCasePlanItem(key="target", kind="target", reason="reviewed",
            evidence_ids=["case:fixture"], case_id=fixed["case_id"], case_version_id=fixed["case_version_id"]),
            phase="case", content_json={"ai_stream_load_plan": plan.model_dump(mode="json"),
                "expected_samples": load["planned_sample_count"]})])
    arguments = {"ai_stream_load_ref": {"schema_version": 1, "workload_id": str(plan.workload_id),
        "plan_sha256": plan.fingerprint}, "_case_action": {"item_key": "target"}}
    binding = bind_case_action(bundle={**context.runtime_context(), "case_execution_managed": True, "attempt_id": "fixture-attempt"},
        arguments=arguments, session_id="fixture-session", turn_id="fixture-turn")
    _, fixed_source = resolve_ai_stream_load_plan(business_arguments(arguments, binding),
        bundle={**context.runtime_context(), "case_execution_managed": True}, binding=binding)
    document.update(plan_sha256=plan.fingerprint, case_source=fixed_source)
    load.update(plan_sha256=plan.fingerprint, workload_id=str(plan.workload_id), case_source=fixed_source)
    job, _, _ = original_job(document)
    job.input_payload = arguments
    job.metadata.update({name: getattr(context, name) for name in ("project_id", "run_id", "run_item_id")},
        attempt_id="fixture-attempt", case_action_binding=binding.model_dump(mode="json"))
    jobs = ToolJobService(InMemoryToolJobStore())
    await jobs.initialize()
    await jobs._store.save_job(job)
    record = ToolExecutionRecord(call_id=job.call_id, job_id=job.id, tool_key=job.tool_key, tool_name=job.tool_name,
        status="completed", summary="compact result is not authoritative", trace_id=job.trace_id,
        output={"sla_result": {"passed": True}})
    receipt = {"schema_version": 1, "steps": [{"item_key": "target", "status": "passed", "summary": "model passed",
        "checks": [{"name": "sample count", "operator": "equals", "expected_path_tokens": ["expected_samples"],
            "observations": [{"call_id": job.call_id, "output_path_tokens": ["metrics", "ai_stream", "sample_count"]}]}]}]}
    return context, jobs, job, record, receipt


async def assess(values, *, records=None, entry="complete"):
    context, jobs, job, record, receipt = values
    service = AgentCaseAssessmentService(jobs)
    kwargs = dict(context=context, receipt=receipt, session_id=job.session_id, turn_id=job.turn_id,
        attempt_id="fixture-attempt", model_key="controlled")
    if entry == "transaction":
        return service.assess_from_evidence(**kwargs, jobs={job.call_id: await jobs.get_job_detail(job.id)},
            inventory=[], lease_token="fixture-lease")
    kwargs["tool_records"] = [record] if records is None else records
    if entry == "steps":
        return await service.assess_steps(**kwargs, requested_item_keys=["target"])
    return await service.assess(**kwargs, lease_token="fixture-lease")


@pytest.mark.asyncio
@pytest.mark.parametrize("entry", ["complete", "steps", "transaction"])
async def test_shared_assessment_enforces_original_failure_even_when_not_referenced(entry):
    values = await source()
    values[-1]["steps"][0]["checks"] = []
    outcome = await assess(values, entry=entry)
    verification, = outcome.verification_results
    assert verification.status.value == "failed"
    assert verification.metadata["checks"][0]["method"] == "server_sla"
    assert verification.metadata["checks"][0]["actual"] is False
    assert verification.evidence[0].source_id == values[2].id
    if entry == "steps":
        assert outcome.results["target"]["status"] == "failed"
    else:
        assert outcome.completion.status == "failed"
        assert outcome.completion.tool_job_id == values[2].id


@pytest.mark.asyncio
@pytest.mark.parametrize("sla,expected", [(criteria(max_ttft_p95_ms=100_000), "passed"),
    (criteria(min_samples_per_stage=3), "blocked")])
async def test_original_pass_and_insufficient_samples_keep_three_state_judgment(sla, expected):
    values = await source(sla=sla)
    outcome = await assess(values)
    assert outcome.completion.status == expected
    check = outcome.verification_results[0].metadata["checks"][-1]
    assert check["actual"] is (True if expected == "passed" else None)
    assert check["status"] == ("passed" if expected == "passed" else "not_run")


@pytest.mark.asyncio
async def test_model_pass_cannot_override_insufficient_ttft_samples():
    from tests.test_ai_stream_sla import mixed_measurement

    values = await source(document=mixed_measurement(criteria(min_samples_per_stage=2, max_ttft_p95_ms=1000)))
    outcome = await assess(values, entry="transaction")
    assert outcome.completion.status == "blocked"
    verification, = outcome.verification_results
    check, = [row for row in verification.metadata["checks"] if row["method"] == "server_sla"]
    assert check["status"] == "not_run" and check["actual"] is None
    assert check["sla_result"]["missing_metrics"] == ["ai_stream.stages.0.ttft_ms.count"]


@pytest.mark.asyncio
async def test_no_owned_measurement_cannot_supply_a_formal_sla_pass():
    values = await source()
    values[-1]["steps"][0]["checks"] = []
    outcome = await assess(values, records=[])
    assert outcome.completion.status == "blocked"
    assert outcome.verification_results[0].metadata["checks"][0]["reason"] == "measurement_missing"


@pytest.mark.asyncio
async def test_a_later_success_does_not_hide_an_unreferenced_owned_sla_failure():
    values = await source(sla=criteria())
    context, jobs, job, record, receipt = values
    failed = job.model_copy(deep=True, update={"id": "failed-job", "call_id": "failed-call"})
    raw = failed.output_payload["raw_metrics"]
    batch = raw["raw_data"]["ai_stream_observations_v1"]
    batch["samples"][0].update(outcome="failed", performance=None)
    from src.application.performance.ai_stream_metrics import summarize_ai_stream_batch
    load = raw["raw_data"]["ai_stream_load_v1"]
    load.update(status="stopped", attempted_sample_count=1, stages=load["stages"][:1])
    load["stages"][0].update(status="stopped", attempted_requests=1)
    batch["samples"] = batch["samples"][:1]
    load["stages"][0]["ai_stream"] = summarize_ai_stream_batch({"schema_version": 1,
        "observation_window_ms": load["stages"][0]["observation_window_ms"], "samples": batch["samples"]})
    raw["samples"] = 1
    report = PerfReportBuilder().build_ai_stream_load(PerfResultParser().parse(RawMetrics(**raw)), run_id=failed.id)
    failed.output_payload.update(PerfReportBuilder().output(report), raw_metrics=raw, ai_stream_load=load)
    failed.status = ToolJobStatus.partial
    await jobs._store.save_job(failed)
    prior = record.model_copy(deep=True, update={"job_id": failed.id, "call_id": failed.call_id, "status": "partial"})
    before = deepcopy([context, receipt, job.output_payload, failed.output_payload])
    outcome = await assess(values, records=[prior, record])
    assert outcome.completion.status == "failed"
    checks = [check for check in outcome.verification_results[0].metadata["checks"] if check["method"] == "server_sla"]
    assert [check["status"] for check in checks] == ["failed", "passed"]
    assert {row.evidence_id for row in outcome.completion.evidence_refs if row.evidence_type == "tool_job"} == {job.id, failed.id}
    assert [context, receipt, job.output_payload, failed.output_payload] == before


@pytest.mark.asyncio
async def test_requirement_body_reader_preserves_the_original_server_sla_check():
    from datetime import datetime, timezone
    from src.application.documents.requirement_execution_checks import body_checks
    from src.schemas.run_management import TestCaseResultRecord
    values = await source()
    outcome = await assess(values)
    context = values[0]
    result = TestCaseResultRecord(id=values[2].id, run_id=context.run_id, run_item_id=context.run_item_id,
        attempt_id="fixture-attempt", attempt_no=1, case_id=context.steps[0].item.case_id,
        case_version_id=context.steps[0].item.case_version_id,
        created_at=datetime.now(timezone.utc), payload_hash="a"*64,
        **outcome.completion.model_dump(exclude={"lease_token"}))
    checks = body_checks(result, "target", context.project_id)
    assert len(checks) == 2
    assert list(checks.values())[-1]["method"] == "server_sla"
    assert list(checks.values())[-1]["status"] == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("damage", ["sla_result", "frozen_sla", "case_source", "missing_raw", "verdict"])
async def test_original_projection_drift_is_rejected_without_exposing_private_inputs(damage, caplog):
    values = await source()
    job = values[2]
    original = deepcopy(job.output_payload)
    if damage == "sla_result": job.output_payload["sla_result"]["passed"] = True
    elif damage == "frozen_sla": job.output_payload["raw_metrics"]["raw_data"]["ai_stream_load_v1"]["sla"]["max_ttft_p95_ms"] = 100_000
    elif damage == "case_source": job.output_payload["raw_metrics"]["raw_data"]["ai_stream_load_v1"]["case_source"]["case_version_id"] = "PRIVATE_SOURCE"
    elif damage == "missing_raw": job.output_payload.pop("raw_metrics")
    else: job.output_payload["verdict"] = "pass"
    await values[1]._store.save_job(job)
    with pytest.raises(ValueError, match="Original AI stream SLA evidence is invalid") as rejected:
        await assess(values)
    assert "PRIVATE_SOURCE" not in str(rejected.value) + caplog.text
    assert job.output_payload != original
