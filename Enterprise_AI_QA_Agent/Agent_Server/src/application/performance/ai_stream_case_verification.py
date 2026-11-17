"""Frozen case criteria consume the original Runner projection, never a model verdict."""
import logging
import re

from src.application.runtime.case_action_binding import CaseActionBinding, business_arguments
from src.application.runtime.tool_job_service import ToolJobService
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.modes.performance_testing_mode.result_parser import PerfResultParser
from src.schemas.tool_job import ToolJobStatus
from src.modes.performance_testing_mode.plan_state import SLAResult
from .ai_stream_sla import AIStreamSLA
from .ai_stream_load import AIStreamLoadPlan, resolve_ai_stream_load_plan
from .engine_adapter import RawMetrics


logger = logging.getLogger(__name__)


def frozen_ai_sla(step):
    source = step.content_json
    raw = source.get("ai_stream_load_plan") if isinstance(source, dict) and step.item.kind != "prepare" else None
    if not isinstance(raw, dict) or raw.get("sla") is None:
        return None
    try:
        return AIStreamLoadPlan.model_validate(raw)
    except (ValueError, TypeError):
        raise ValueError("Frozen case AI stream SLA plan is invalid") from None


def verify_ai_stream_case_job(context, step, plan, job):
    """Reuse the single Parser/Builder and the existing fixed-action resolver.

    Counterparts: prepare_ai_stream_history and server cleanup coverage. A model
    receipt cannot select which owned SLA results count toward case acceptance.
    """
    source = None
    if job is not None and job.status in {ToolJobStatus.completed, ToolJobStatus.partial}:
        try:
            binding = CaseActionBinding.model_validate(job.metadata.get("case_action_binding"))
            bundle = {**context.runtime_context(), "case_execution_managed": True, "attempt_id": binding.attempt_id}
            resolved, source = resolve_ai_stream_load_plan(business_arguments(job.input_payload, binding),
                bundle=bundle, binding=binding)
            if binding.item_key != step.item.key or resolved != plan:
                raise ValueError("Frozen AI stream source differs")
        except (ValueError, TypeError):
            logger.warning("agent_case_ai_sla_source_rejected", extra={"run_item_id": context.run_item_id,
                "plan_item_key": step.item.key, "tool_job_id": job.id, "error_type": "fixed_source"})
            raise ValueError("Original AI stream SLA evidence is invalid") from None
    return verify_ai_stream_case_projection(plan, job, source=source)


def verify_ai_stream_case_projection(plan, job, *, source):
    """Shared original projection for Assessment and persisted requirement consumers."""
    check = {"name": "固定AI逐阶段SLA", "method": "server_sla", "expected": True,
        "expected_path_tokens": ["ai_stream_load_plan", "sla"],
        "plan_sha256": plan.fingerprint, "sla": plan.sla.model_dump(mode="json"),
        "actual": None, "status": "not_run", "reason": "measurement_missing"}
    if job is None or job.status not in {ToolJobStatus.completed, ToolJobStatus.partial}:
        return check
    try:
        output = job.output_payload
        parsed = PerfResultParser().parse(RawMetrics(**output["raw_metrics"]))
        report = PerfReportBuilder().build_ai_stream_load(parsed, run_id=job.id)
        load = parsed.metrics.ai_stream_load
        stages = [(stage["concurrency"], stage["planned_requests"]) for stage in load["stages"]]
        planned_stages = [(stage.concurrency, stage.requests) for stage in plan.stages]
        if (source is None or load.get("case_source") != source
                or load["plan_sha256"] != plan.fingerprint or load["workload_id"] != str(plan.workload_id)
                or load.get("sla") != plan.sla.model_dump(mode="json")
                or load["planned_sample_count"] != sum(stage.requests for stage in plan.stages)
                or load.get("stage_plan") != ([stage.model_dump(mode="json") for stage in plan.stages]
                    if any(stage.duration_seconds is not None for stage in plan.stages) or plan.sla.window_seconds is not None else None)
                or stages != planned_stages[:len(stages)] or len(stages) > len(planned_stages)
                or output.get("run_id") != job.id or output.get("run_intent") != report.run_intent
                or output.get("verdict") != report.verdict or output.get("execution_status") != report.execution_status
                or ToolJobService._output_hash(output.get("sla_result")) != ToolJobService._output_hash(report.sla_result.model_dump())
                or ToolJobService._output_hash(output.get("metrics")) != ToolJobService._output_hash(parsed.metrics.model_dump())):
            raise ValueError("Original AI stream SLA projection differs from its frozen case")
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        logger.warning("agent_case_ai_sla_source_rejected", extra={"tool_job_id": job.id, "error_type": type(exc).__name__})
        raise ValueError("Original AI stream SLA evidence is invalid") from None
    check.update(actual=report.sla_result.passed,
        status="passed" if report.verdict == "pass" else "failed" if report.verdict == "fail" else "not_run",
        reason=report.verdict, sla_result=report.sla_result.model_dump(), tool_job_id=job.id,
        observations=[{"call_id": job.call_id, "output_path_tokens": ["sla_result", "passed"]}])
    logger.info("agent_case_ai_sla_assessed", extra={"tool_job_id": job.id, "status": check["status"]})
    return check


def validate_ai_stream_case_check(check):
    """Validate the stored server check before exposing it as a requirement candidate."""
    if (check.get("method") != "server_sla" or check.get("expected") is not True
            or check.get("expected_path_tokens") != ["ai_stream_load_plan", "sla"]
            or not re.fullmatch(r"[0-9a-f]{64}", str(check.get("plan_sha256", "")))
            or AIStreamSLA.model_validate(check.get("sla")).model_dump(mode="json") != check["sla"]):
        raise ValueError("Stored server AI SLA check differs from its frozen criterion")
    if check.get("reason") == "measurement_missing":
        if check.get("status") != "not_run" or check.get("actual") is not None:
            raise ValueError("Missing AI SLA evidence cannot grant a result")
        return
    result = SLAResult.model_validate(check.get("sla_result"))
    status = "failed" if result.passed is False else "passed" if result.passed is True else "not_run"
    if (result.scope != "ai_stream_stages" or result.model_dump() != check["sla_result"]
            or check.get("actual") is not result.passed or check.get("status") != status
            or check.get("reason") != {"passed": "pass", "failed": "fail", "not_run": "inconclusive"}[status]
            or len(check.get("observations", [])) != 1
            or check["observations"][0].get("output_path_tokens") != ["sla_result", "passed"]
            or not check.get("tool_job_id")):
        raise ValueError("Stored server AI SLA check differs from its original result")
