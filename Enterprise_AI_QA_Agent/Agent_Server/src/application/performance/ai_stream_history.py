"""Project a reliable SDK ToolJob and original measurement into history.

The existing Parser/Builder own statistics and verdicts. This projection
grants no execution/recovery permission and stores no request or credentials.
"""
import hashlib
import json
import logging
from uuid import UUID

from src.application.runtime.tool_job_service import ToolJobService
from src.schemas.tool_job import ToolJobStatus, ToolOutputObservation
from src.modes.performance_testing_mode.result_parser import PerfResultParser
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from .ai_stream_load import AIStreamLoadPlan, AIStreamLoadReference
from .engine_adapter import RawMetrics


logger = logging.getLogger(__name__)


def prepare_ai_stream_history(job, measurement: bytes, *, project_id: str):
    try:
        project_id = str(UUID(project_id))
        if (job.tool_key != "performance-test-runner" or job.status not in {ToolJobStatus.completed, ToolJobStatus.partial}
                or job.started_at is None or job.completed_at is None):
            raise ValueError("History requires its original terminal ToolJob")
        output = job.output_payload
        observation = ToolOutputObservation.model_validate(job.metadata.get("tool_output_observation"))
        if observation.non_execution is not None:
            raise ValueError("A non-executed tool is not a load measurement")
        artifacts = [value for value in output["artifacts"] if value.get("type") == "ai_stream_load_json"]
        if len(artifacts) != 1:
            raise ValueError("History requires one original measurement artifact")
        artifact = artifacts[0]
        digest = hashlib.sha256(measurement).hexdigest()
        if artifact.get("sha256") != digest or type(artifact.get("size_bytes")) is not int or artifact["size_bytes"] != len(measurement):
            raise ValueError("History measurement bytes differ from the original artifact")
        document = json.loads(measurement)
        if (set(document) - {"schema_version", "binding_id", "tool_job_id", "plan_sha256", "raw_metrics", "case_source"}
                or type(document["schema_version"]) is not int or document["schema_version"] != 1
                or document["tool_job_id"] != job.id or document["binding_id"] != job.metadata.get("framework_binding_id")):
            raise ValueError("History measurement source differs from its original ToolJob")
        parsed = PerfResultParser().parse(RawMetrics(**document["raw_metrics"]))
        report = PerfReportBuilder().build_ai_stream_load(parsed, run_id=job.id)
        load = parsed.metrics.ai_stream_load
        if (load["plan_sha256"] != document["plan_sha256"] or output["run_id"] != job.id
                or output["verdict"] != report.verdict or output["execution_status"] != load["status"]
                or output.get("run_intent") != report.run_intent
                or ToolJobService._output_hash(output["sla_result"]) != ToolJobService._output_hash(report.sla_result.model_dump())
                or observation.status != ("completed" if load["status"] == "completed" else "partial")
                or output.get("project_id") not in {None, project_id}
                or ToolJobService._output_hash(output["metrics"]) != ToolJobService._output_hash(parsed.metrics.model_dump())):
            raise ValueError("History report differs from its original measured projection")
        raw_load = document["raw_metrics"]["raw_data"]["ai_stream_load_v1"]
        if ToolJobService._output_hash(output["ai_stream_load"]) != ToolJobService._output_hash(raw_load):
            raise ValueError("History load metadata changed after measurement")
        case_source = load.get("case_source")
        if case_source != document.get("case_source") or (case_source is not None and case_source["project_id"] != project_id):
            raise ValueError("History fixed case source belongs to another project")
        arguments = job.input_payload
        if "ai_stream_load_ref" in arguments:
            reference = AIStreamLoadReference.model_validate(arguments["ai_stream_load_ref"])
            workload_id, fingerprint = str(reference.workload_id), reference.plan_sha256
        else:
            plan = AIStreamLoadPlan.model_validate(arguments["ai_stream_load_plan"])
            workload_id, fingerprint = str(plan.workload_id), plan.fingerprint
            if (plan.sla.model_dump(mode="json") if plan.sla is not None else None) != load.get("sla"):
                raise ValueError("History SLA differs from the original inline workload")
            if load.get("stage_plan") != ([stage.model_dump(mode="json") for stage in plan.stages]
                    if any(stage.duration_seconds is not None for stage in plan.stages)
                        or plan.sla is not None and plan.sla.window_seconds is not None else None):
                raise ValueError("History stages differ from the original inline workload")
        if workload_id != load["workload_id"] or fingerprint != load["plan_sha256"]:
            raise ValueError("History measurement differs from the frozen workload")
        source = {"schema_version": 1, "tool_job_id": job.id, "session_id": job.session_id,
            "turn_id": job.turn_id, "binding_id": document["binding_id"], "workload_id": workload_id,
            "plan_sha256": fingerprint, "measurement_sha256": digest,
            "returned_output_sha256": observation.output_hash}
        if case_source is not None:
            source["case_source"] = case_source
        return {"run_id": job.id, "plan_id": fingerprint, "project_id": project_id,
            "engine": "python_sdk", "backend": "python", "source_kind": "ai_stream_sdk", "source": source,
            "status": job.status.value, "run_intent": report.run_intent, "target_url": None,
            "metrics": parsed.metrics.model_dump(), "verdict": report.verdict,
            "started_at": job.started_at, "completed_at": job.completed_at}
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        logger.warning("performance_ai_history_source_rejected", extra={"operation_id": getattr(job, "id", None),
            "error_type": type(exc).__name__, "recovery_reason": "measurement_source_invalid"})
        raise ValueError("AI stream history source is invalid") from None
