"""Read frozen API assertions through the original bridge and native Job only."""
import logging

from src.application.runtime.case_action_binding import _digest
from src.application.compatibility.mode_context import mode_call_scope
from src.modes.api_testing_mode.campaign_state import ApiTaskDefinition, ApiTestTask
from src.modes.api_testing_mode.http_observation import HTTP_OBSERVATION_KEY, http_target
from src.modes.compatibility_testing_mode.result_aggregator import CompatibilityResultAggregator
from src.schemas.http_observation import HttpResponseObservation
from src.schemas.tool_job import ToolJobStatus


logger = logging.getLogger(__name__)


async def observe_api_requests(*, plan, tasks, bound_results, jobs):
    """Counterparts: ApiWorkerResultReader, bound bridge evidence and API executor.

    These facts describe the service-side HTTP request. A Runner environment
    selector does not prove where its browser/OS/device executed.
    """
    cases = {case.case_id: case for case in plan.cases}
    observations = []
    for task in tasks:
        for case_id in task.case_ids:
            case = cases[case_id]
            if case.api_task is None:
                continue
            row = await _observe_case(task=task, case=case, bound=bound_results.get(task.task_id), jobs=jobs)
            logger.info("compatibility_api_assertions_observed", extra={
                "task_id": task.task_id, "case_id": case_id, "environment_id": task.environment_id,
                "tool_job_id": row.get("tool_job_id"), "status": row["status"], "reason_code": row["reason"],
                "assertion_count": row["assertion_count"],
            })
            observations.append(row)
    return observations


async def _observe_case(*, task, case, bound, jobs):
    expected = {"worker_action": "execute_task", "task": case.api_task.model_dump(mode="json"),
        "compatibility_environment": task.metadata["environment"], "compatibility_case_ids": [case.case_id]}
    indices = [index for index, call in enumerate(task.mode_calls)
        if call.get("tool_key") == "api-test-runner" and _digest(call.get("arguments")) == _digest(expected)]
    if len(indices) != 1:
        raise ValueError("Original fixed API call definition differs")
    index = indices[0]
    row = {"scope": "compatibility_api_request_assertions_only", "execution_authority": False,
        "environment_verified": False, "task_id": task.task_id, "environment_id": task.environment_id,
        "case_id": case.case_id, "status": "not_run", "assertion_count": 0,
        "passed_count": 0, "failed_count": 0, "checks": [], "reason": "mode_result_unbound"}
    if bound is None:
        return row
    receipt, evidence = bound
    row.update(execution_id=evidence.reference.execution_id, artifact_id=receipt.artifact_id)
    results = evidence.response["mode_call_results"]
    if index >= len(results):
        return {**row, "reason": "native_api_result_missing"}
    result = results[index]
    job = await jobs.get_job(result.get("job_id") or "")
    if job is None:
        return {**row, "reason": "native_api_job_missing"}
    row["tool_job_id"] = job.id
    _validate_native_job(task, evidence.reference, index, expected, result, job, jobs)
    if job.status not in {ToolJobStatus.completed, ToolJobStatus.partial, ToolJobStatus.failed}:
        return {**row, "reason": "native_api_job_unsettled"}
    output = job.output_payload
    if output.get("worker_kind") != "api_test_task_execution" or not isinstance(output.get("task_result"), dict):
        return {**row, "reason": "native_api_response_missing"}
    response = ApiTestTask.model_validate(output["task_result"])
    if _digest(ApiTaskDefinition.model_validate(output["task_result"]).model_dump(mode="json")) != _digest(expected["task"]):
        raise ValueError("Native API result definition differs from its frozen case")
    if response.request_outcome != "completed" or not _network_observation(response, case.api_task):
        return {**row, "reason": "native_api_http_origin_missing"}
    return {**row, **CompatibilityResultAggregator.evaluate_api_response(case.api_task, response)}


def _validate_native_job(task, reference, index, expected, result, job, jobs):
    session_id, turn_id, _identity = mode_call_scope(task, protocol=job.metadata.get("compatibility_mode_scope"))
    if (job.tool_key != "api-test-runner" or result.get("tool_key") != job.tool_key
        or result.get("call_id") != job.call_id
        or job.call_id != f"{task.task_id}-{reference.execution_id}-mode-call-{index + 1}"
        or job.session_id != session_id
        or job.turn_id != turn_id
        or any(job.metadata.get(key) != _identity[key] for key in (
            "project_id", "run_id", "run_item_id", "attempt_id") if key in _identity)
        or _digest(job.metadata.get("compatibility_mode_execution")) != _digest(reference.model_dump(mode="json"))
        or type(job.metadata.get("compatibility_mode_call_index")) is not int
        or job.metadata["compatibility_mode_call_index"] != index
        or _digest(job.input_payload) != _digest(expected) or _digest(result.get("input")) != _digest(expected)
        or _digest(result.get("output")) != _digest(job.output_payload)
        or result.get("status") != job.status.value):
        raise ValueError("Original native API Job differs from its bound bridge result")
    # Native returned-output checkpoints bind the exact persisted output too.
    observation = jobs._output_observation(job)
    if observation.status != job.status.value or observation.non_execution is not None:
        raise ValueError("Native API Job has no matching executed-output checkpoint")


def _network_observation(response, definition):
    raw = response.execution_checkpoint.get(HTTP_OBSERVATION_KEY)
    if raw is None:
        return False
    observation = HttpResponseObservation.model_validate(raw)
    first, last = observation.hops[0], observation.hops[-1]
    target = http_target(definition.full_url)
    if (observation.acquisition != "network" or first.method.upper() != definition.method.upper()
        or any(getattr(first.target, field) != getattr(target, field) for field in ("scheme", "host", "port", "path"))
        or last.status_code != response.response_status):
        raise ValueError("Native API HTTP response origin differs from the fixed request")
    return True
