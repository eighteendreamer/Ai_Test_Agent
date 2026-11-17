"""History projection uses the original §490 Worker measurement fixture."""
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
import traceback

import pytest

from src.application.runtime.tool_job_service import ToolJobService
from src.modes.performance_testing_mode.report_builder import PerfReportBuilder
from src.schemas.tool_job import ToolJobRecord
from tests.test_ai_stream_stage_report import captured, parse


def original_job(document=None):
    document = captured() if document is None else document
    measurement = json.dumps(document, ensure_ascii=False, indent=2).encode()
    builder = PerfReportBuilder()
    report = builder.build_ai_stream_load(parse(document), run_id=document["tool_job_id"])
    source = document["case_source"]
    output = {**builder.output(report, project_id=source["project_id"]),
        "raw_metrics": document["raw_metrics"],
        "ai_stream_load": document["raw_metrics"]["raw_data"]["ai_stream_load_v1"]}
    output["artifacts"].insert(0, {"type": "ai_stream_load_json", "path": "rustfs://fixture/measurement.json",
        "sha256": hashlib.sha256(measurement).hexdigest(), "size_bytes": len(measurement)})
    now = datetime(2026, 11, 17, tzinfo=timezone.utc)
    job = ToolJobRecord(id=document["tool_job_id"], session_id="fixture-session", turn_id="fixture-turn",
        trace_id="history", call_id="fixture-call", tool_key="performance-test-runner", tool_name="Performance",
        status="completed" if report.execution_status == "completed" else "partial",
        created_at=now, updated_at=now, started_at=now, completed_at=now,
        input_payload={"ai_stream_load_ref": {"schema_version": 1,
            "workload_id": output["ai_stream_load"]["workload_id"], "plan_sha256": document["plan_sha256"]}},
        output_payload=output, metadata={"framework_binding_id": document["binding_id"],
            "tool_output_observation": {"schema_version": 1,
                "status": "completed" if report.execution_status == "completed" else "partial",
                "output_hash": ToolJobService._output_hash(output), "observed_at": now.isoformat()}})
    return job, measurement, source["project_id"]


def project(job, raw, owner):
    from src.application.performance.ai_stream_history import prepare_ai_stream_history
    return prepare_ai_stream_history(job, raw, project_id=owner)


def test_original_measurement_projects_sdk_identity_without_private_payload_or_http_engine():
    job, raw, owner = original_job()
    before = deepcopy(job)
    record = project(job, raw, owner)
    assert record["run_id"] == job.id and record["plan_id"] == captured()["plan_sha256"]
    assert record["engine"] == "python_sdk" and record["backend"] == "python"
    assert record["source_kind"] == "ai_stream_sdk" and record["target_url"] is None
    assert record["metrics"] == job.output_payload["metrics"]
    assert record["source"]["binding_id"] == captured()["binding_id"]
    assert record["source"]["measurement_sha256"] == hashlib.sha256(raw).hexdigest()
    assert record["source"]["case_source"] == captured()["case_source"]
    assert "request_json" not in json.dumps(record, default=str) and "execution_owner_token" not in json.dumps(record, default=str)
    assert job == before


def test_known_stopped_measurement_stays_partial_and_inconclusive_in_history():
    from src.application.performance.ai_stream_metrics import summarize_ai_stream_batch

    # Explicit fault variant of the actual fixture; not a live provider failure.
    document = captured()
    raw = document["raw_metrics"]["raw_data"]
    batch, load = raw["ai_stream_observations_v1"], raw["ai_stream_load_v1"]
    batch["samples"] = batch["samples"][:1]
    batch["samples"][0].update(outcome="failed", performance=None)
    load.update(status="stopped", attempted_sample_count=1, stages=load["stages"][:1])
    stage, = load["stages"]
    stage.update(status="stopped", attempted_requests=1)
    stage["ai_stream"] = summarize_ai_stream_batch({"schema_version": 1,
        "observation_window_ms": stage["observation_window_ms"], "samples": batch["samples"]})
    document["raw_metrics"]["samples"] = 1
    job, measurement, owner = original_job(document)
    row = project(job, measurement, owner)
    assert row["status"] == "partial" and row["verdict"] == "inconclusive"
    assert row["metrics"]["ai_stream_load"]["unattempted_sample_count"] == 2
    assert row["metrics"]["ai_stream"]["failed_count"] == 1


@pytest.mark.parametrize("field,value", [("sla_result", {"passed": False, "violations": [], "missing_metrics": []}),
    ("run_intent", "regression")])
def test_history_recomputes_sla_and_intent_from_original_measurement(field, value):
    job, raw, owner = original_job()
    job.output_payload[field] = value
    with pytest.raises(ValueError, match="AI stream history source is invalid"):
        project(job, raw, owner)


@pytest.mark.parametrize("damage", ["running", "foreign_project", "bytes", "missing_observation", "run_id",
    "binding", "reference", "metrics", "verdict", "missing_artifact", "duplicate_artifact", "missing_clock"])
def test_damaged_original_cannot_create_history_or_leak_its_private_payload(damage, caplog):
    job, raw, owner = original_job()
    marker = "PRIVATE_AI_HISTORY_PAYLOAD"
    if damage == "running": job.status = "running"
    elif damage == "foreign_project": owner = "00000000-0000-0000-0000-000000000001"
    elif damage == "bytes": raw += b" "
    elif damage == "missing_observation": job.metadata.pop("tool_output_observation")
    elif damage == "run_id": job.output_payload["run_id"] = marker
    elif damage == "binding": job.metadata["framework_binding_id"] = marker
    elif damage == "reference": job.input_payload["ai_stream_load_ref"]["plan_sha256"] = "f" * 64
    elif damage == "metrics": job.output_payload["metrics"]["ai_stream"]["sample_count"] = marker
    elif damage == "verdict": job.output_payload["verdict"] = "pass"
    elif damage == "missing_artifact": job.output_payload["artifacts"] = job.output_payload["artifacts"][1:]
    elif damage == "duplicate_artifact": job.output_payload["artifacts"].append(deepcopy(job.output_payload["artifacts"][0]))
    else: job.completed_at = None
    with pytest.raises(ValueError) as rejected:
        project(job, raw, owner)
    rendered = "".join(traceback.format_exception(rejected.type, rejected.value, rejected.tb))
    assert marker not in rendered + caplog.text
    assert str(rejected.value) == "AI stream history source is invalid"
