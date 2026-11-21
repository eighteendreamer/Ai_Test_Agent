"""Reevaluate page assertions from the bound native Job and its original artifacts."""
import logging

from src.application.runtime.case_action_binding import _digest
from src.application.compatibility.native_mode_result import read_projected_native_output, validate_native_mode_job
from src.application.compatibility.browser_environment import evaluate_browser_environment
from src.application.testing.browser_task_checks import evaluate_browser_task_checks
from src.modes.compatibility_testing_mode.contracts import EnvironmentSpec
from src.modes.compatibility_testing_mode.mode_invoker import CompatibilityModeInvocationPlanner
from src.schemas.browser_environment import BrowserEnvironmentObservation
from src.schemas.browser_task import BrowserTaskDefinition
from src.schemas.browser_task_observation import BrowserTaskPageObservation
from src.schemas.tool_job import ToolJobStatus

logger = logging.getLogger(__name__)


async def observe_browser_tasks(*, plan, tasks, bound_results, jobs):
    cases, rows = {case.case_id: case for case in plan.cases}, []
    for task in tasks:
        for case_id in task.case_ids:
            case = cases[case_id]
            if case.browser_task is None:
                continue
            row = await _observe_case(task, case, bound_results.get(task.task_id), jobs)
            logger.info("compatibility_browser_assertions_observed", extra={"task_id": task.task_id,
                "case_id": case_id, "environment_id": task.environment_id, "tool_job_id": row.get("tool_job_id"),
                "status": row["status"], "reason_code": row["reason"], "assertion_count": row["assertion_count"]})
            logger.info("compatibility_browser_environment_observed", extra={"task_id": task.task_id,
                "case_id": case_id, "environment_id": task.environment_id, "status": row["environment_status"],
                "reason_code": row["reason"], "result_count": len(row["environment_checks"])})
            rows.append(row)
    return rows


async def _observe_case(task, case, bound, jobs):
    environment = EnvironmentSpec.model_validate(task.metadata["environment"])
    expected = {"action": "execute_task", "task": case.browser_task.model_dump(mode="json"),
        "launch": CompatibilityModeInvocationPlanner._browser_launch(environment),
        "compatibility_environment": task.metadata["environment"], "compatibility_case_ids": [case.case_id]}
    indices = [index for index, call in enumerate(task.mode_calls) if call.get("tool_key") == "browser-control"
        and _digest(call.get("arguments")) == _digest(expected)]
    if len(indices) != 1:
        raise ValueError("Original fixed browser definition differs")
    index = indices[0]
    row = {"scope": "compatibility_native_browser_assertions_only", "execution_authority": False,
        "environment_verified": False, "environment_status": "unverifiable", "environment_checks": [],
        "task_id": task.task_id, "environment_id": task.environment_id, "case_id": case.case_id,
        "status": "not_run", "assertion_count": 0, "passed_count": 0, "failed_count": 0, "checks": [],
        "reason": "mode_result_unbound"}
    if bound is None:
        return row
    receipt, evidence = bound
    row.update(execution_id=evidence.reference.execution_id, artifact_id=receipt.artifact_id)
    results = evidence.response["mode_call_results"]
    if index >= len(results):
        return {**row, "reason": "native_browser_result_missing"}
    result = results[index]
    job = await jobs.get_job(result.get("job_id") or "")
    if job is None:
        return {**row, "reason": "native_browser_job_missing"}
    row["tool_job_id"] = job.id
    projected = await read_projected_native_output(job, jobs)
    validate_native_mode_job(task, evidence.reference, index, expected, result, job, jobs,
        tool_key="browser-control", projected_output=projected)
    if job.status not in {ToolJobStatus.completed, ToolJobStatus.partial, ToolJobStatus.failed}:
        return {**row, "reason": "native_browser_job_unsettled"}
    output = job.output_payload
    raw = output.get("task_result")
    if output.get("worker_kind") != "native_browser_task_execution" or not isinstance(raw, dict):
        return {**row, "reason": "native_browser_result_missing"}
    definition = BrowserTaskDefinition.model_validate(raw.get("definition"))
    if _digest(definition.model_dump(mode="json")) != _digest(expected["task"]):
        raise ValueError("Native browser definition differs from its frozen case")
    if raw.get("browser_environment") is None:
        return {**row, "reason": "native_browser_environment_missing"}
    native = BrowserEnvironmentObservation.model_validate(raw["browser_environment"])
    if (any(raw["browser_environment"].get(key) != getattr(native, key)
            for key in ("implementation_version", "scope", "acquisition"))
        or raw["browser_environment"].get("execution_authority") is not False):
        raise ValueError("Native browser environment has no explicit acquisition format")
    if native.allocation is None:
        return {**row, "reason": "native_browser_allocation_missing"}
    if (not native.allocation.lease_namespace or not native.allocation.host_id
        or native.session_name != raw.get("session_name") or output.get("target_url") != definition.target_url
        or not isinstance(raw.get("observations"), list)):
        raise ValueError("Native browser environment differs from its page execution")
    observations = [BrowserTaskPageObservation.model_validate(value).model_dump(mode="json")
        for value in raw["observations"]]
    if any(value["session_name"] != native.session_name or value["allocation_id"] != native.allocation.allocation_id
        or value["page_url"] != raw.get("page_url") for value in observations):
        raise ValueError("Native browser observations differ from their session, page or allocation")
    return {**row, **evaluate_browser_task_checks(definition, observations),
        **evaluate_browser_environment(environment, native), "browser_environment": native.model_dump(mode="json"),
        "reason": "native_browser_assertions_evaluated"}
