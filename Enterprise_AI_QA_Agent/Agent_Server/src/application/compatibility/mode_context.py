"""Project the original governed dispatch identity into its native mode calls."""
from src.application.runtime.case_action_binding import CaseActionBinding

ROOT_SCOPE = "original-case-root-v1"


def mode_call_scope(task, *, protocol=ROOT_SCOPE):
    """Reuse the server-owned origin; Runner report metadata grants no identity.

    Counterparts: ToolExecutionContext.job_metadata and read_dispatch_result.
    Child calls inherit identity only, never the parent's action permission.
    """
    if protocol not in {None, ROOT_SCOPE}:
        raise ValueError("Unknown compatibility mode identity protocol")
    origin = task.metadata.get("case_action_origin") if protocol == ROOT_SCOPE else None
    if origin is None:
        return str(task.metadata.get("session_id") or ""), str(task.metadata.get("turn_id") or task.dispatch_id), {}
    if (not isinstance(origin, dict) or origin.get("tool_key") != "compatibility-test-runner"
            or not origin.get("tool_job_id") or not origin.get("call_id")):
        raise ValueError("Original compatibility dispatch identity is invalid")
    binding = CaseActionBinding.model_validate(origin.get("case_action_binding"))
    fields = ("project_id", "run_id", "run_item_id", "plan_id", "attempt_id")
    if not all(getattr(binding, key) for key in (*fields, "session_id", "turn_id")):
        raise ValueError("Original compatibility dispatch identity is incomplete")
    # The existing bridge owns a dispatch Turn. Root run correlation is not
    # native graph-loop ownership: sharing the parent's Turn would insert an
    # unprepared child Job into the graph's exact native tool inventory.
    return binding.session_id, task.dispatch_id, {
        **{key: getattr(binding, key) for key in fields}, "test_run_id": binding.run_id,
    }
