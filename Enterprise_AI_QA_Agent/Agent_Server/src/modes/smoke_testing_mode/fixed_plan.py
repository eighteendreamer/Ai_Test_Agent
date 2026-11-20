"""Verify a loaded Smoke plan against the original claimed case projection."""
from src.application.runtime.case_action_binding import _digest, fixed_action_context
from src.application.runtime.case_operation import _verification_source
from src.modes.smoke_testing_mode.contracts import SmokeExecutionPlan


def validate_fixed_smoke_plan(plan, *, bundle, binding):
    """Reuse fixed-action ownership, not current case lookup or model arguments.

    No upstream counterpart (checked: fixed_action_context,
    resolve_ai_stream_load_plan, SmokePlanStore, v4 §12.1–§12.2): the Smoke
    catalog's immutable version is independent of the claimed case version.
    A case freezes its native plan under content_json.smoke_plan; an owned
    preparation uses instructions.smoke_plan, following the original source
    rule. Approval cannot substitute a plan or change its selection.
    """
    formal = fixed_action_context(bundle)
    if formal is None:
        if bundle.get("case_execution") is not None or binding is not None:
            raise ValueError("Smoke execution requires its original fixed action context")
        return
    if (binding is None or binding.context_sha256 != _digest(formal.execution_json())
            or any(getattr(binding, key) != getattr(formal, key) for key in (
                "project_id", "run_id", "run_item_id", "plan_id"))):
        raise ValueError("Smoke plan differs from its fixed case action binding")
    step = next((step for step in formal.steps if step.item.key == binding.item_key), None)
    if step is None or binding.phase != step.phase:
        raise ValueError("Smoke plan requires its owned fixed execution item")
    frozen = SmokeExecutionPlan.model_validate(_verification_source(step).get("smoke_plan"))
    # These fields are storage/lifecycle receipts written by the original
    # store, not execution inputs. Cases, selection, assertions, target,
    # project, plan identity/version and all other content remain exact.
    operational = {"status", "updated_at", "rustfs_uris"}
    if (frozen.project_scope != formal.project_id
            or frozen.model_dump(mode="json", exclude=operational) != plan.model_dump(mode="json", exclude=operational)):
        raise ValueError("Smoke catalog plan differs from its claimed reviewed plan")
