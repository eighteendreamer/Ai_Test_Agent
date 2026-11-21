"""Deterministic v2 matrix projection over original governed tool records."""
import logging

from src.application.compatibility.case_verification import frozen_compatibility_plan, query_source_material
from src.application.compatibility.matrix_adjudication import matrix_selection, validate_matrix_projection
from src.application.runtime.case_action_binding import _digest, bind_case_action, fixed_action_context
from src.application.runtime.case_operation import _verification_source
from src.modes.compatibility_testing_mode.result_aggregator import CompatibilityResultAggregator
from src.schemas.tool_runtime import ToolExecutionRecord


logger = logging.getLogger(__name__)


def project_matrix_record(record, *, records, context, session_id, turn_id, trace_id):
    """Record authenticity belongs to the governed bridge/native result reader.

    Match the formal reader's original query/dispatch/selection and matrix rules,
    without fetching a new environment, rebuilding a Job or granting authority.
    """
    domain, source = CompatibilityResultAggregator.unassessed_matrix(), {}
    if (record.get("status") not in {"partial", "completed"}
        or (record.get("input") or {}).get("action") != "get_dispatch_result"
        or "matrix_adjudication" not in (record.get("output") or {})):
        return domain, source
    try:
        query = ToolExecutionRecord.model_validate(record)
        originals = [item for item in records if item.get("job_id") == query.input.get("origin_tool_job_id")]
        if len(originals) != 1:
            raise ValueError("Original compatibility matrix dispatch is unavailable")
        origin = ToolExecutionRecord.model_validate(originals[0])
        if (origin.tool_key != "compatibility-test-runner" or origin.status not in {"partial", "completed"}
            or query.call_id == origin.call_id or query.trace_id != trace_id or origin.trace_id != trace_id):
            raise ValueError("Original compatibility matrix record identities differ")
        binding = bind_case_action(bundle=context, arguments=query.input, session_id=session_id, turn_id=turn_id)
        origin_binding = bind_case_action(bundle=context, arguments=origin.input, session_id=session_id, turn_id=turn_id)
        formal = fixed_action_context(context)
        if binding is None or origin_binding is None or formal is None:
            raise ValueError("Original compatibility matrix has no frozen case context")
        step = next(step for step in formal.steps if step.item.key == binding.item_key)
        plan = frozen_compatibility_plan(step)
        if plan is None:
            raise ValueError("Original compatibility matrix criterion is unavailable")
        fixed = _verification_source(step)
        selection = matrix_selection(plan, selected_case_ids=fixed.get("selected_case_ids"),
            selected_environment_ids=fixed.get("selected_environment_ids"))
        output, tasks = query_source_material(plan, query_input=query.input, origin_input=origin.input,
            output=query.output, origin_output=origin.output, binding=binding, origin_binding=origin_binding,
            query_job_id=query.job_id, origin_job_id=origin.job_id, origin_call_id=origin.call_id,
            selection=selection)
        domain = validate_matrix_projection(plan, output["matrix_adjudication"], tasks=tasks, **selection)
        if output.get("adjudication_status") != domain["adjudication_status"]:
            raise ValueError("Original compatibility matrix envelope differs")
        source = {"origin_tool_job_id": origin.job_id, "dispatch_id": output["dispatch_id"],
            "matrix_adjudication": domain,
            "source_records_sha256": _digest({"query": query.model_dump(mode="json"),
                "origin": origin.model_dump(mode="json")})}
    except (ValueError, TypeError, KeyError, AttributeError, StopIteration) as exc:
        logger.warning("compatibility_verification_source_rejected", extra={
            "tool_job_id": record.get("job_id"), "error_type": type(exc).__name__, "rules_version": 2})
        raise ValueError("Original compatibility matrix Verification source is invalid") from exc
    return domain, source
