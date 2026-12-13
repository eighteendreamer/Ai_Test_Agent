"""Export a proven committed review without claiming, repairing or invoking it.

Reference: require_application_commit/validate_runtime_result_binding and the
fixed root ledger/evidence ports. They retain the original validation rules;
this offline projection adds no application or recovery permissions.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
from pathlib import Path
from uuid import uuid4

from scripts.code_review_quality_gate import Capture, Dataset, ROOT, digest, load_dataset
from src.application.models.framework_model_evidence import FrameworkModelEvidence
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_application_projection import require_application_commit
from src.runtime.framework_message_stages import message_stage_table, validate_message_stage
from src.runtime.framework_runtime_results import RESULT_KEY, _prepared_graph_input, validate_runtime_result_binding
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.runtime.postgres_runtime_owner import configure_runtime_owner_transaction
from src.schemas.runtime_binding import RuntimeBinding


logger = logging.getLogger(__name__)


def _read_committed(settings, *, dataset, case_id, task_id, session_id):
    selected = Dataset.model_validate(dataset)
    matches = [case for case in selected.cases if case.case_id == case_id]
    if len(matches) != 1:
        raise ValueError("Capture needs exactly one declared dataset case")
    case, = matches
    ledger = PostgresFrameworkModelCalls(settings)
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        configure_runtime_owner_transaction(cur, settings)
        cur.execute("SELECT transaction_timestamp() AS observed_at, pg_current_snapshot()::text AS snapshot_id")
        observation = cur.fetchone()
        cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s AND session_id=%s",
            (task_id, session_id))
        task = cur.fetchone()
        if task is None or task["operation"] != "message" or task["runtime_binding"] is None:
            raise ValueError("Capture requires its bound original message task")
        binding = RuntimeBinding.model_validate(task["runtime_binding"])
        if binding.session_id != session_id or binding.turn_id != task["turn_id"] or not task["project_id"]:
            raise ValueError("Capture task has no matching formal project and Turn identity")
        cur.execute(f"SELECT record FROM {message_stage_table(settings)} WHERE task_id=%s AND binding_id=%s",
            (task_id, binding.binding_id))
        row = cur.fetchone()
        if row is None:
            raise ValueError("Capture has no original message stage")
        stage = validate_message_stage(row["record"])
        cur.execute(f"SELECT metadata FROM {settings.database.postgres_session_table} WHERE id=%s", (session_id,))
        session = cur.fetchone()
        if session is None:
            raise ValueError("Capture Session is missing")
        # The same application proof reader rechecks original snapshot, events,
        # transcript, model ledger and tool facts. Never trust latest text.
        proof = require_application_commit(cur, settings, session, binding, stage)
        raw = (stage.source_manifest or {}).get(RESULT_KEY)
        if raw is None:
            raise ValueError("Capture requires the original retained result asset")
        cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE id=%s AND session_id=%s",
            (raw["task_id"], session_id))
        producer = cur.fetchone()
        if producer is None or producer["runtime_binding"] != task["runtime_binding"]:
            raise ValueError("Capture result producer differs from its binding")
        asset = validate_runtime_result_binding(cur, settings, binding, stage, producer, raw, committed=True)
        graph = _prepared_graph_input(stage, producer)
        if (graph is None or graph.schema_version != 2 or asset.runtime_result.state.get("mode_key") != "code_review"
            or graph.context.get("project_id") != task["project_id"]):
            raise ValueError("Capture requires the prepared code-review input")
        marker = graph.context.get("review_quality")
        expected_files = {key: item.sha256 for key, item in case.files.items()}
        if (not isinstance(marker, dict) or marker.get("dataset_sha256") != digest(dataset)
            or marker.get("case_id") != case_id or marker.get("files") != expected_files):
            raise ValueError("Capture differs from its pre-run benchmark declaration")
        snapshot = ledger._snapshot(cur, binding)
        # No as_of upper bound: only closed execution intervals can become a
        # stable measurement of the original run, independently of read time.
        intervals = ledger.root_activity_intervals_in_transaction(cur, binding, snapshot=snapshot)
        elapsed = sum((end - start).total_seconds() for start, end in intervals)
    return case, binding, graph, asset, proof, snapshot, marker, elapsed, observation


async def export_committed_review(settings, *, dataset, case_id, task_id, session_id, objects, capture_kind):
    values = await asyncio.to_thread(_read_committed, settings, dataset=dataset,
        case_id=case_id, task_id=task_id, session_id=session_id)
    case, binding, graph, asset, proof, snapshot, marker, elapsed, observation = values
    tool_sets = set()
    request_hashes = []
    repeated_usage = []
    evidence = FrameworkModelEvidence(objects=objects)
    for call in snapshot.calls:
        ref = call.request
        if ref is None or ref.sha256 != call.intent.request_sha256:
            raise ValueError("Capture requires the original model request object")
        request = await evidence.read(ref)
        if (request.get("configuration_fingerprint") != call.intent.model_config_fingerprint
            or not isinstance(request.get("tools"), list)):
            raise ValueError("Capture model request configuration or tool schema is unavailable")
        tool_sets.add(digest(request["tools"]))
        request_hashes.append(ref.sha256)
        # As in completed graph recovery, only the settled response belongs
        # to this call. Legacy/non-streaming observations remain unknown.
        repeated = None
        if call.settled_response_id is not None:
            selected, = [row for row in call.response_observations if row.observation_id == call.settled_response_id]
            payload = await evidence.read_response(binding, call.intent, selected.response)
            stream = payload.get("observations", {}).get("stream_performance_v1")
            if stream is not None:
                repeated = "repeated_terminal_usage" in stream["limitations"]
        repeated_usage.append(repeated)
    state = asset.runtime_result.state
    from src.schemas.framework_cognitive_result import validate_cognitive_completion

    guidance = validate_cognitive_completion(state["context_bundle"], state["model_response_summary"])
    if guidance is None:
        raise ValueError("Capture requires its selected cognitive result")
    measured = all(call.usage is not None for call in snapshot.calls)
    capture = {"schema_version": 1, "case_id": case_id, "dataset_sha256": digest(dataset),
        "result": guidance.model_dump(mode="json"), "configuration": {
            "model_key": graph.model_key, "model_config_sha256": binding.model_config_fingerprint,
            "prompt_sha256": digest({"system_prompt": graph.system_prompt,
                "messages": graph.messages, "framework_messages": graph.framework_messages}),
            "skills_sha256": digest(graph.context.get("skill_prompt_snapshots")),
            "tools_sha256": digest(sorted(tool_sets)), "runtime_version": binding.runtime_version,
            "environment_sha256": marker["environment_sha256"], "capture_kind": capture_kind},
        "measurements": {"model_calls": len(snapshot.calls) if all(call.started_at is not None for call in snapshot.calls) else None,
            "input_tokens": sum(call.usage.input_tokens for call in snapshot.calls) if measured else None,
            "output_tokens": sum(call.usage.output_tokens for call in snapshot.calls) if measured else None,
            "elapsed_seconds": elapsed},
        "origin": {"schema_version": 1, "scope": "committed_review_observation",
            "session_id": binding.session_id, "turn_id": binding.turn_id, "project_id": graph.context["project_id"],
            "root_task_id": task_id, "result_task_id": asset.task_id, "commit_task_id": proof.task_id,
            "snapshot_id": asset.runtime_result.snapshot.id, "binding_sha256": binding.fingerprint,
            "graph_input_sha256": graph.asset_sha256, "result_asset_sha256": asset.asset_sha256,
            "application_commit_sha256": digest(proof.model_dump(mode="json")),
            "model_calls_sha256": asset.model_calls_sha256,
            "tool_trace_sha256": digest(state.get("framework_messages")),
            "source_manifest_sha256": digest({key: item.sha256 for key, item in case.files.items()}),
            "elapsed_scope": "persisted_execution_envelope", "environment_source": "benchmark_pre_run_declaration"}}
    Capture.model_validate(capture)
    logger.info("code_review_quality_capture_exported", extra={"task_id": task_id,
        "session_id": session_id, "binding_id": binding.binding_id, "model_call_count": len(snapshot.calls)})
    return {"capture": capture, "observation": {"scope": "repeatable_read_committed_observation",
        "authoritative": False, "observed_at": observation["observed_at"].isoformat(),
        "postgres_snapshot": observation["snapshot_id"], "capture_sha256": digest(capture),
        "output_tokens_by_call": [call.usage.output_tokens if call.usage is not None else None
            for call in snapshot.calls],
        "repeated_terminal_usage_by_call": repeated_usage,
        "request_object_sha256": request_hashes, "tool_schema_sets_sha256": sorted(tool_sets)}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--capture-kind", choices=("local_synthetic", "external_capture"), required=True)
    parser.add_argument("--output-root", type=Path, default=ROOT / "artifacts/review-captures")
    args = parser.parse_args()
    folder = args.output_root / uuid4().hex
    folder.mkdir(parents=True)
    path = folder / "report.json"
    identity = {"run_id": folder.name, "capture_tool_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    path.write_text(json.dumps({**identity, "status": "running", "release_ready": False}), encoding="utf-8")

    async def run():
        from src.application.artifacts.artifact_storage_service import ArtifactStorageService
        from src.core.config import get_settings

        settings = get_settings()
        objects = ArtifactStorageService(settings)
        try:
            return await export_committed_review(settings, dataset=load_dataset(args.dataset),
                case_id=args.case_id, task_id=args.task_id, session_id=args.session_id,
                objects=objects, capture_kind=args.capture_kind)
        finally:
            await objects.close()

    try:
        exported = asyncio.run(run())
        (folder / "captures.json").write_text(json.dumps([exported["capture"]], indent=2, ensure_ascii=False), encoding="utf-8")
        (folder / "observation.json").write_text(json.dumps(exported["observation"], indent=2), encoding="utf-8")
        report = {"status": "exported", "release_ready": False, "capture_sha256": exported["observation"]["capture_sha256"]}
    except Exception as exc:
        logger.warning("code_review_quality_capture_failed", extra={"task_id": args.task_id,
            "session_id": args.session_id, "error_type": type(exc).__name__})
        report = {"status": "failed", "release_ready": False, "error_type": type(exc).__name__,
            "operation": "capture_committed_review"}
    report.update(identity)
    path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({"directory": str(folder), **report}))
    return 0 if report["status"] == "exported" else 1


if __name__ == "__main__":
    raise SystemExit(main())
