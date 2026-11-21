"""Read only the original governed dispatch, without promoting Runner claims."""
from src.application.runtime.case_action_binding import CaseActionBinding, _digest, business_arguments, fixed_action_context
from src.application.compatibility.api_observations import observe_api_requests
from src.application.compatibility.browser_observations import observe_browser_tasks
from src.modes.compatibility_testing_mode.fixed_plan import validate_fixed_compatibility_plan
from src.schemas.compatibility_runner import CompatibilityQueuedTask, RUNNER_DISPATCH_METADATA_KEYS, runner_mode_definition
from src.schemas.tool_job import ToolJobStatus
from src.modes.compatibility_testing_mode.contracts import CompatibilityPlan, compatibility_selection_ids
from src.modes.compatibility_testing_mode.result_aggregator import CompatibilityResultAggregator
from src.modes.compatibility_testing_mode.report_builder import CompatibilityReportBuilder


def _task_definition(task):
    # Same definition sources as enqueue replay and the existing journal reader;
    # assignment, timestamps, result and Runner observations remain observations.
    return {"task_id": task.task_id, "dispatch_id": task.dispatch_id, "plan_id": task.plan_id,
        "environment_id": task.environment_id, **runner_mode_definition(task),
        "metadata": {k: v for k, v in task.metadata.items() if k in RUNNER_DISPATCH_METADATA_KEYS}}


async def read_dispatch_result(*, arguments, context, jobs, queue):
    """Counterparts: mode-result query, read_task_snapshot and fixed action binding."""
    bundle = getattr(context, "context_bundle", None) or {}
    fixed = fixed_action_context(bundle)
    current = getattr(context, "case_action_binding", None)
    if fixed is None or current is None:
        raise ValueError("Original governed compatibility context is required")
    if jobs is None or queue is None:
        raise RuntimeError("Compatibility dispatch query services are not configured")
    dispatch_id, origin_id = arguments.get("dispatch_id"), arguments.get("origin_tool_job_id")
    if not isinstance(dispatch_id, str) or not dispatch_id or not isinstance(origin_id, str) or not origin_id:
        raise ValueError("Original dispatch and ToolJob identities are required")
    job = await jobs.get_job(origin_id)
    if (job is None or job.tool_key != "compatibility-test-runner"
            or job.status not in {ToolJobStatus.partial, ToolJobStatus.completed}
            or job.session_id != context.session_id or job.turn_id != context.turn_id
            or not job.call_id):
        raise ValueError("Original dispatch ToolJob differs")
    binding = CaseActionBinding.model_validate(job.metadata.get("case_action_binding"))
    for field in CaseActionBinding.model_fields:
        if field != "wire_arguments_sha256" and getattr(binding, field) != getattr(current, field):
            raise ValueError("Original fixed dispatch scope differs")
    if (binding.session_id != context.session_id or binding.turn_id != context.turn_id
            or binding.attempt_id != bundle.get("attempt_id")
            or binding.context_sha256 != _digest(fixed.execution_json())):
        raise ValueError("Original dispatch context differs")
    native = business_arguments(job.input_payload, binding)
    if native.get("action") not in {"execute_approved_plan", "execute", "run"}:
        raise ValueError("Original ToolJob is not a dispatch")
    plan = CompatibilityPlan.model_validate(native.get("plan") or native.get("approved_plan"))
    validate_fixed_compatibility_plan(plan,
        selected_case_ids=compatibility_selection_ids(native["selected_case_ids"]) if native.get("selected_case_ids") is not None else None,
        selected_environment_ids=compatibility_selection_ids(native["selected_environment_ids"]) if native.get("selected_environment_ids") is not None else None,
        bundle=bundle, binding=binding)
    payload = job.output_payload
    dispatch = payload.get("dispatch_plan")
    queued = payload.get("runner_queue")
    if (not isinstance(dispatch, dict) or dispatch.get("dispatch_id") != dispatch_id
            or dispatch.get("plan_id") != plan.plan_id or dispatch.get("plan_version") != plan.version
            or not isinstance(queued, dict) or not isinstance(queued.get("tasks"), list)):
        raise ValueError("Original dispatch projection differs")
    originals = [CompatibilityQueuedTask.model_validate(row) for row in queued["tasks"]]
    if not originals or len({row.task_id for row in originals}) != len(originals):
        raise ValueError("Original task set is empty or duplicated")
    expected_origin = {"tool_job_id": job.id, "tool_key": job.tool_key, "call_id": job.call_id,
        "case_action_binding": binding.model_dump(mode="json")}
    tasks, bound_results = await queue.read_dispatch_evidence_snapshot(dispatch_id)
    by_id = {row.task_id: row for row in tasks}
    if set(by_id) != {row.task_id for row in originals}:
        raise ValueError("Original dispatch task set differs")
    ordered = []
    for original in originals:
        task = by_id[original.task_id]
        if (original.dispatch_id != dispatch_id or original.plan_id != plan.plan_id
                or _digest(original.metadata.get("case_action_origin")) != _digest(expected_origin)
                or _digest(_task_definition(task)) != _digest(_task_definition(original))):
            raise ValueError("Original dispatch task definition differs")
        ordered.append(task.model_dump(mode="json"))
    terminal = all(row.status in {"completed", "failed", "cancelled"} for row in tasks)
    api_observations = await observe_api_requests(plan=plan, tasks=tasks, bound_results=bound_results, jobs=jobs)
    browser_observations = await observe_browser_tasks(plan=plan, tasks=tasks, bound_results=bound_results, jobs=jobs)
    domain = CompatibilityResultAggregator.adjudicate_matrix(plan=plan, tasks=tasks,
        api_observations=api_observations, browser_observations=browser_observations,
        selected_case_ids=compatibility_selection_ids(native["selected_case_ids"]) if native.get("selected_case_ids") is not None else None,
        selected_environment_ids=compatibility_selection_ids(native["selected_environment_ids"]) if native.get("selected_environment_ids") is not None else None)
    return {
        "status": "partial", "ok": True, "action": "get_dispatch_result",
        "phase": "aggregating" if terminal else "running",
        "scope": "compatibility_dispatch_observation_only", "execution_authority": False,
        "adjudication_status": domain["adjudication_status"], "runner_terminal": terminal,
        "origin_tool_job_id": job.id, "dispatch_id": dispatch_id,
        "runner_results": ordered,
        "api_observations": api_observations,
        "browser_observations": browser_observations,
        "matrix_adjudication": domain,
        "report_markdown": CompatibilityReportBuilder().build_matrix_markdown(plan, domain, tasks=tasks,
            selected_case_ids=domain["selected_case_ids"], selected_environment_ids=domain["selected_environment_ids"]),
        "summary": (
            "原Runner交付已终结，矩阵独立断言与环境要求已裁决。"
            if terminal and domain["adjudication_status"] == "assessed"
            else "原Runner交付已终结，矩阵仍待独立断言与差异裁决。"
            if terminal else "原Runner交付尚未终结，未取得领域裁决."
        ),
    }
