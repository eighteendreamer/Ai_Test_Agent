"""Frozen compatibility criteria require a domain verdict, beyond echoed inputs."""
import logging

from src.application.runtime.case_action_binding import CaseActionBinding, _digest, business_arguments
from src.application.runtime.case_operation import _verification_source
from src.application.runtime.tool_job_service import ToolJobService
from src.application.compatibility.matrix_adjudication import matrix_selection, validate_assessed_matrix
from src.modes.compatibility_testing_mode.contracts import CompatibilityPlan, compatibility_selection_ids
from src.modes.compatibility_testing_mode.result_aggregator import CompatibilityResultAggregator
from src.schemas.compatibility_runner import CompatibilityQueuedTask
from src.schemas.tool_job import ToolJobStatus


logger = logging.getLogger(__name__)


def frozen_compatibility_plan(step):
    source = _verification_source(step)
    if "compatibility_plan" not in source:
        return None
    try:
        return CompatibilityPlan.model_validate(source["compatibility_plan"])
    except (TypeError, ValueError):
        raise ValueError("Frozen compatibility matrix is invalid") from None


def _original_binding(job):
    binding = CaseActionBinding.model_validate(job.metadata.get("case_action_binding"))
    if (job.tool_key != "compatibility-test-runner" or not job.call_id
        or job.session_id != binding.session_id or job.turn_id != binding.turn_id
        or binding.wire_arguments_sha256 != _digest(job.input_payload)
        or any(job.metadata.get(key) != getattr(binding, key) for key in (
            "project_id", "run_id", "run_item_id", "attempt_id"))):
        raise ValueError("Original compatibility matrix binding differs")
    return binding


def _original_output(job):
    observation = ToolJobService._output_observation(job)
    if (job.status not in {ToolJobStatus.completed, ToolJobStatus.partial}
        or observation.status != job.status.value or observation.non_execution is not None):
        raise ValueError("Original compatibility matrix output checkpoint differs")
    return job.output_payload


def _query_source(plan, job, origin_job, selection):
    """Use the query's original input, output checkpoint and dispatch binding."""
    if origin_job is None or origin_job.id == job.id:
        raise ValueError("Original compatibility matrix dispatch is unavailable")
    binding, origin_binding = _original_binding(job), _original_binding(origin_job)
    return query_source_material(plan, query_input=job.input_payload, origin_input=origin_job.input_payload,
        output=_original_output(job), origin_output=_original_output(origin_job),
        binding=binding, origin_binding=origin_binding, query_job_id=job.id,
        origin_job_id=origin_job.id, origin_call_id=origin_job.call_id, selection=selection)


def query_source_material(plan, *, query_input, origin_input, output, origin_output, binding,
    origin_binding, query_job_id, origin_job_id, origin_call_id, selection):
    """Shared alignment after the caller authenticates original Jobs or records.

    The formal reader checks original Job observations above; normal governed
    records and the native result reader authenticate the other caller's records.
    This pure comparison is not a receipt or permission to execute/recover.
    """
    if (any(not isinstance(value, str) or not value for value in (query_job_id, origin_job_id, origin_call_id))
        or query_job_id == origin_job_id):
        raise ValueError("Original compatibility matrix dispatch is unavailable")
    if any(getattr(binding, key) != getattr(origin_binding, key)
        for key in CaseActionBinding.model_fields if key != "wire_arguments_sha256"):
        raise ValueError("Original compatibility matrix query belongs to another dispatch scope")
    native = business_arguments(query_input, binding)
    origin_input = business_arguments(origin_input, origin_binding)
    original_plan = CompatibilityPlan.model_validate(origin_input.get("plan") or origin_input.get("approved_plan"))
    original_selection = matrix_selection(plan,
        selected_case_ids=compatibility_selection_ids(origin_input["selected_case_ids"])
            if origin_input.get("selected_case_ids") is not None else None,
        selected_environment_ids=compatibility_selection_ids(origin_input["selected_environment_ids"])
            if origin_input.get("selected_environment_ids") is not None else None)
    dispatch = origin_output["dispatch_plan"]
    if (native.get("action") != "get_dispatch_result"
        or origin_input.get("action") not in {"execute_approved_plan", "execute", "run"}
        or original_plan != plan or original_selection != selection
        or native.get("origin_tool_job_id") != origin_job_id
        or output.get("origin_tool_job_id") != origin_job_id
        or not isinstance(native.get("dispatch_id"), str) or not native["dispatch_id"]
        or native["dispatch_id"] != output.get("dispatch_id") or native["dispatch_id"] != dispatch["dispatch_id"]
        or dispatch["plan_id"] != plan.plan_id or dispatch["plan_version"] != plan.version
        or output.get("action") != "get_dispatch_result"
        or output.get("scope") != "compatibility_dispatch_observation_only"
        or output.get("execution_authority") is not False):
        raise ValueError("Original compatibility matrix query source differs")
    tasks = [CompatibilityQueuedTask.model_validate(row) for row in origin_output["runner_queue"]["tasks"]]
    expected_origin = {"tool_job_id": origin_job_id, "tool_key": "compatibility-test-runner",
        "call_id": origin_call_id, "case_action_binding": origin_binding.model_dump(mode="json")}
    if not tasks or any(task.dispatch_id != dispatch["dispatch_id"] or task.plan_id != plan.plan_id
        or _digest(task.metadata.get("case_action_origin")) != _digest(expected_origin) for task in tasks):
        raise ValueError("Original compatibility matrix task source differs")
    return output, tasks


def verify_compatibility_case_projection(plan, job, *, origin_job=None, selection=None):
    """One projection for Assessment and the persisted requirement reader."""
    expected = plan.model_dump(mode="json")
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
        matrix = job.output_payload.get("matrix_adjudication")
        if isinstance(matrix, dict) and matrix.get("adjudication_status") == "assessed":
            try:
                if selection is None:
                    raise ValueError("Frozen compatibility selection is unavailable")
                output, tasks = _query_source(plan, job, origin_job, selection)
                matrix = validate_assessed_matrix(plan, matrix, tasks=tasks, **selection)
                if output.get("adjudication_status") != matrix["adjudication_status"]:
                    raise ValueError("Original compatibility matrix envelope differs")
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                logger.warning("agent_case_compatibility_source_rejected", extra={
                    "tool_job_id": job.id, "error_type": type(exc).__name__})
                raise ValueError("Original compatibility matrix evidence is invalid") from exc
            check.update(**selection, origin_tool_job_id=origin_job.id, dispatch_id=output["dispatch_id"],
                actual=matrix, status=matrix["status"], reason=matrix["reason"],
                observations=[{"call_id": job.call_id, "output_path_tokens": ["matrix_adjudication"]}])
    logger.info("agent_case_compatibility_adjudicated" if check["status"] != "not_run"
        else "agent_case_compatibility_not_assessed", extra={"tool_job_id": job.id if job else None,
            "reason_code": check["reason"], "status": check["status"]})
    return check


def verify_compatibility_case_job(context, step, plan, job, *, origin_job=None):
    source = _verification_source(step)
    selection = matrix_selection(plan, selected_case_ids=source.get("selected_case_ids"),
        selected_environment_ids=source.get("selected_environment_ids"))
    matrix = job.output_payload.get("matrix_adjudication") if job is not None else None
    if isinstance(matrix, dict) and matrix.get("adjudication_status") == "assessed":
        try:
            binding = _original_binding(job)
            if (binding.context_sha256 != _digest(context.execution_json()) or binding.item_key != step.item.key
                or binding.phase != step.phase or any(getattr(binding, key) != getattr(context, key)
                    for key in ("project_id", "run_id", "run_item_id", "plan_id"))):
                raise ValueError("Frozen compatibility context differs")
        except (ValueError, TypeError, KeyError, AttributeError) as exc:
            raise ValueError("Original compatibility matrix evidence is invalid") from exc
    return verify_compatibility_case_projection(plan, job, origin_job=origin_job, selection=selection)


def compatibility_case_sources(plan, owned_jobs, *, selection):
    """Queries replace only their verified original dispatch, never another one."""
    by_id = {job.id: job for job in owned_jobs}
    roots, queries = [], {}
    for job in owned_jobs:
        native = job.input_payload
        if native.get("action") == "get_dispatch_result" and job.status in {ToolJobStatus.completed, ToolJobStatus.partial}:
            origin = by_id.get(native.get("origin_tool_job_id"))
            try:
                _query_source(plan, job, origin, selection)
            except (ValueError, TypeError, KeyError, AttributeError) as exc:
                raise ValueError("Original compatibility matrix query source is invalid") from exc
            queries.setdefault(origin.id, []).append(job)
        else:
            roots.append(job)
    return [(max(queries[job.id], key=lambda entry: (entry.created_at, entry.id)), job)
        if job.id in queries else (job, None) for job in roots]


def validate_compatibility_case_check(check):
    """Rebuild assessed cells and retain exact historical pending semantics."""
    try:
        plan = CompatibilityPlan.model_validate(check["expected"])
        expected = plan.model_dump(mode="json")
        domain = CompatibilityResultAggregator.unassessed_matrix()
        observations = check["observations"]
        if (check.get("method") != "server_compatibility"
            or check.get("expected_path_tokens") != ["compatibility_plan"]
            or _digest(check["expected"]) != _digest(expected) or check.get("plan_sha256") != _digest(expected)
            or not isinstance(observations, list)):
            raise ValueError("Invalid original matrix criterion")
        if check.get("status") in {"passed", "failed"}:
            selection = matrix_selection(plan, selected_case_ids=check["selected_case_ids"],
                selected_environment_ids=check["selected_environment_ids"])
            actual = validate_assessed_matrix(plan, check["actual"], **selection)
            if (any(check[key] != value for key, value in selection.items())
                or actual["status"] != check["status"] or actual["reason"] != check.get("reason")
                or any(not isinstance(check.get(key), str) or not check[key]
                    for key in ("tool_job_id", "origin_tool_job_id", "dispatch_id"))
                or len(observations) != 1 or not isinstance(observations[0].get("call_id"), str)
                or not observations[0]["call_id"]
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
    except (TypeError, ValueError, KeyError, AttributeError):
        raise ValueError("Stored compatibility matrix check differs from its original criterion") from None
