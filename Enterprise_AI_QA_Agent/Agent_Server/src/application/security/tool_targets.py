"""Declared execution URL positions; host decisions remain in the existing policy."""
from typing import Any

from src.application.runtime.browser_commands import browser_command_navigation_target


def declared_execution_targets(tool_key: str, arguments: dict[str, Any]) -> list[Any]:
    """Counterparts: native browser/API inputs and the compatibility mode planner.

    Read only arguments used as request/navigation targets. Scripts, expected
    values, notes and unselected cases are not navigation declarations.
    """
    task = arguments.get("task")
    targets = [task.get("target")] if isinstance(task, dict) else []
    action = str(arguments.get("action") or "").strip().lower()
    if tool_key == "browser-control":
        targets.append(browser_command_navigation_target(arguments))
        if action == "execute_task" and isinstance(task, dict):
            targets.append(task.get("target_url"))
    if (tool_key == "api-test-runner" and isinstance(task, dict)
        and str(arguments.get("worker_action") or "").strip().lower() == "execute_task"):
        targets.append(task.get("full_url"))
    if tool_key == "compatibility-test-runner" and action in {"execute_approved_plan", "execute", "run"}:
        targets.extend(_compatibility_targets(arguments))
    return targets


def _compatibility_targets(arguments):
    from src.modes.compatibility_testing_mode.contracts import compatibility_selection_ids

    plan = arguments.get("plan") or arguments.get("approved_plan")
    if not isinstance(plan, dict) or not isinstance(plan.get("cases"), list):
        return []  # The original domain input validator rejects malformed plans.
    selected = set(compatibility_selection_ids(arguments.get("selected_case_ids")))
    cases = [case for case in plan["cases"] if isinstance(case, dict)
        and (not selected or case.get("case_id") in selected)]
    targets, legacy = [], False
    for case in cases:
        native = False
        for key, field in (("api_task", "full_url"), ("browser_task", "target_url")):
            task = case.get(key)
            if isinstance(task, dict):
                targets.append(task.get(field))
                native = True
        legacy = legacy or not native
    if legacy:
        product = plan.get("product")
        if isinstance(product, dict):
            targets.append(product.get("entrypoint"))
    return targets
