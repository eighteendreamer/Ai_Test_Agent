"""Frozen compatibility criteria require a domain verdict, beyond echoed inputs."""
import logging

from src.application.runtime.case_action_binding import _digest
from src.application.runtime.case_operation import _verification_source
from src.modes.compatibility_testing_mode.contracts import CompatibilityPlan
from src.modes.compatibility_testing_mode.result_aggregator import CompatibilityResultAggregator


logger = logging.getLogger(__name__)


def frozen_compatibility_plan(step):
    source = _verification_source(step)
    if "compatibility_plan" not in source:
        return None
    try:
        return CompatibilityPlan.model_validate(source["compatibility_plan"])
    except (TypeError, ValueError):
        raise ValueError("Frozen compatibility matrix is invalid") from None


def verify_compatibility_case_job(context, step, plan, job):
    """Use the existing server-SLA/coverage assessment pattern.

    The current native compatibility tool queues work; its report endpoint
    explicitly has adjudication_status=not_assessed. Neither a completed
    ToolJob nor a model-selected equality check supplies a matrix verdict.
    Keep this requirement unassessed until the original asynchronous Runner
    evidence and domain adjudicator are connected. Do not invent a positive
    proof format or treat a reported pass boolean as that adjudicator.
    """
    expected = plan.model_dump(mode="json")
    if job is not None:
        output = job.output_payload if isinstance(getattr(job, "output_payload", None), dict) else {}
        matrix = output.get("matrix_adjudication")
        if (isinstance(matrix, dict) and output.get("scope") == "compatibility_dispatch_observation_only"
            and output.get("execution_authority") is False
            and matrix.get("plan_sha256") == _digest(expected)
            and matrix.get("adjudication_status") == "assessed"
            and matrix.get("status") in {"passed", "failed"}
            and isinstance(matrix.get("cells"), list) and matrix["cells"]):
            status = matrix["status"]
            observations = [{"call_id": job.call_id, "output_path_tokens": ["matrix_adjudication"]}]
            check = {
                "name": "固定兼容矩阵领域裁决", "method": "server_compatibility",
                "expected_path_tokens": ["compatibility_plan"], "expected": expected,
                "plan_sha256": _digest(expected), "actual": matrix,
                "status": status, "reason": matrix.get("reason"),
                "observations": observations, "tool_job_id": job.id,
            }
            logger.info("agent_case_compatibility_adjudicated", extra={
                "run_item_id": context.run_item_id, "tool_job_id": job.id,
                "reason_code": check["reason"], "status": status,
            })
            return check
    domain = CompatibilityResultAggregator.unassessed_matrix()
    check = {
        "name": "固定兼容矩阵领域裁决", "method": "server_compatibility",
        "expected_path_tokens": ["compatibility_plan"], "expected": expected,
        "plan_sha256": _digest(expected), "actual": domain["actual"], "status": domain["status"],
        "reason": domain["reason"], "observations": [],
    }
    if job is not None:
        check.update(tool_job_id=job.id,
            observations=[{"call_id": job.call_id, "output_path_tokens": []}])
    logger.info("agent_case_compatibility_not_assessed", extra={
        "run_item_id": context.run_item_id, "tool_job_id": job.id if job is not None else None,
        "reason_code": check["reason"], "status": check["status"],
    })
    return check


def validate_compatibility_case_check(check):
    """Read the original pending domain criterion without granting a verdict."""
    try:
        expected = CompatibilityPlan.model_validate(check["expected"]).model_dump(mode="json")
        domain = CompatibilityResultAggregator.unassessed_matrix()
        observations = check["observations"]
        if (check.get("method") == "server_compatibility"
            and check.get("status") in {"passed", "failed"}
            and check.get("reason") in {"native_browser_matrix_adjudicated", "native_matrix_assertion_failed"}):
            actual = check.get("actual")
            if (not isinstance(actual, dict) or actual.get("adjudication_status") != "assessed"
                or actual.get("status") != check.get("status")
                or actual.get("plan_sha256") != _digest(expected)
                or not isinstance(actual.get("cells"), list) or not actual["cells"]
                or not isinstance(check.get("tool_job_id"), str) or not check["tool_job_id"]
                or len(observations) != 1
                or set(observations[0]) != {"call_id", "output_path_tokens"}
                or observations[0]["output_path_tokens"] != ["matrix_adjudication"]):
                raise ValueError("Invalid assessed matrix criterion")
            return
        if (check.get("method") != "server_compatibility"
                or check.get("expected_path_tokens") != ["compatibility_plan"]
                or _digest(check["expected"]) != _digest(expected)
                or check.get("plan_sha256") != _digest(expected)
                or check.get("actual") is not domain["actual"] or check.get("status") != domain["status"]
                or check.get("reason") != domain["reason"]
                or not isinstance(observations, list)
                or (check.get("tool_job_id") is None and observations != [])
                or (check.get("tool_job_id") is not None and (
                    not isinstance(check["tool_job_id"], str) or not check["tool_job_id"]
                    or len(observations) != 1 or set(observations[0]) != {"call_id", "output_path_tokens"}
                    or not isinstance(observations[0]["call_id"], str) or not observations[0]["call_id"]
                    or observations[0]["output_path_tokens"] != []))):
            raise ValueError("Invalid pending matrix criterion")
    except (TypeError, ValueError, KeyError):
        raise ValueError("Stored compatibility matrix check differs from its original criterion") from None
