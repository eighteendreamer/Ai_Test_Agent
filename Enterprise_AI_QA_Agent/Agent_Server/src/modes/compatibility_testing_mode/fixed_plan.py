"""Bind the native matrix and effective selection to the claimed case source."""
from src.application.runtime.case_action_binding import _digest, fixed_action_context
from src.application.runtime.case_operation import _verification_source
from src.modes.compatibility_testing_mode.contracts import CompatibilityPlan


def _selected_ids(selected, known):
    if (len(set(known)) != len(known) or selected is not None and (
            not isinstance(selected, list) or not selected
            or any(not isinstance(value, str) for value in selected)
            or not set(selected).issubset(known))):
        raise ValueError("Fixed compatibility matrix selection is invalid")
    wanted = set(known if selected is None else selected)
    return [value for value in known if value in wanted]


def validate_fixed_compatibility_plan(plan, *, selected_case_ids, selected_environment_ids, bundle, binding):
    """Use the original fixed-item source rule for cases and owned preparations.

    Counterparts: validate_fixed_smoke_plan and the original compatibility
    dispatcher's ID filtering. Formal case JSON freezes compatibility_plan
    with optional selected_case_ids/selected_environment_ids. Missing selections
    retain the dispatcher's all-items meaning; argument order does not change
    the plan-ordered matrix. This check grants no execution or result authority.
    """
    formal = fixed_action_context(bundle)
    if formal is None:
        if bundle.get("case_execution") is not None or binding is not None:
            raise ValueError("Compatibility execution requires its original fixed action context")
        return
    if (binding is None or binding.context_sha256 != _digest(formal.execution_json())
            or any(getattr(binding, key) != getattr(formal, key) for key in (
                "project_id", "run_id", "run_item_id", "plan_id"))):
        raise ValueError("Compatibility plan differs from its fixed case action binding")
    step = next((step for step in formal.steps if step.item.key == binding.item_key), None)
    if step is None or binding.phase != step.phase:
        raise ValueError("Compatibility plan requires its owned fixed execution item")
    source = _verification_source(step)
    frozen = CompatibilityPlan.model_validate(source.get("compatibility_plan"))
    if frozen.model_dump(mode="json") != plan.model_dump(mode="json"):
        raise ValueError("Compatibility matrix differs from its claimed reviewed plan")
    for field, selected, known in (
        ("selected_case_ids", selected_case_ids, [case.case_id for case in frozen.cases]),
        ("selected_environment_ids", selected_environment_ids,
            [environment.environment_id for environment in frozen.environments]),
    ):
        if _selected_ids(selected, known) != _selected_ids(source.get(field), known):
            raise ValueError("Compatibility selection differs from its claimed reviewed plan")
