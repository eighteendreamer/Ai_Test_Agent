"""Original native Job checks shared by domain observation readers."""
from src.application.runtime.case_action_binding import _digest
from src.application.compatibility.mode_context import mode_call_scope
from src.runtime.tool_output_delivery import DELIVERY_KEY, OBSERVATION_KEY
from src.schemas.tool_job import ToolJobStatus


def validate_native_mode_job(task, reference, index, expected, result, job, jobs, *, tool_key, projected_output):
    session_id, turn_id, identity = mode_call_scope(task, protocol=job.metadata.get("compatibility_mode_scope"))
    if (job.tool_key != tool_key or result.get("tool_key") != job.tool_key
        or result.get("call_id") != job.call_id
        or job.call_id != f"{task.task_id}-{reference.execution_id}-mode-call-{index + 1}"
        or job.session_id != session_id or job.turn_id != turn_id
        or any(job.metadata.get(key) != identity[key] for key in (
            "project_id", "run_id", "run_item_id", "attempt_id") if key in identity)
        or _digest(job.metadata.get("compatibility_mode_execution")) != _digest(reference.model_dump(mode="json"))
        or type(job.metadata.get("compatibility_mode_call_index")) is not int
        or job.metadata["compatibility_mode_call_index"] != index
        or _digest(job.input_payload) != _digest(expected) or _digest(result.get("input")) != _digest(expected)
        or result.get("status") != job.status.value):
        raise ValueError("Original native Job differs from its bound bridge result")
    parked = job.status == ToolJobStatus.waiting_resource
    if parked:
        projected_output = _project_original_resource_wait(job)
    if _digest(result.get("output")) != _digest(projected_output):
        raise ValueError("Original native output differs from its bound bridge result")
    if parked:
        return
    observation = jobs._output_observation(job)
    if observation.status != job.status.value or observation.non_execution is not None:
        raise ValueError("Native Job has no matching executed-output checkpoint")


def _project_original_resource_wait(job):
    from src.application.runtime.tool_runtime_service import ToolRuntimeService

    # ToolRuntimeService parks this sanitized return in metadata; its output
    # observer only records completed, partial, or failed returns.
    returned = job.metadata.get("output_payload")
    if (job.completed_at is not None or job.output_payload or job.artifact_count
            or OBSERVATION_KEY in job.metadata or DELIVERY_KEY in job.metadata
            or not isinstance(returned, dict) or returned.get("status") != job.status.value
            or not isinstance(returned.get("waiting_reason"), str) or not returned["waiting_reason"].strip()):
        raise ValueError("Native resource wait differs from its original parked Job")
    return ToolRuntimeService.project_record_output(tool_key=job.tool_key, result=returned,
        session_id=job.session_id, artifacts=[], metadata=job.metadata)


async def read_projected_native_output(job, jobs):
    from src.application.runtime.tool_runtime_service import ToolRuntimeService

    artifacts = await jobs.list_artifacts(tool_job_id=job.id)
    if (len(artifacts) != job.artifact_count or len({row.id for row in artifacts}) != len(artifacts)
        or any((row.tool_job_id, row.session_id, row.turn_id, row.tool_key)
            != (job.id, job.session_id, job.turn_id, job.tool_key) for row in artifacts)):
        raise ValueError("Native artifacts differ from their original Job")
    return ToolRuntimeService.project_record_output(tool_key=job.tool_key, result=job.output_payload,
        session_id=job.session_id, artifacts=artifacts, metadata=job.metadata)
