"""Exact committed SDK releases, restored imports and original pending/ACK.

The full formal graph/SDK executes in the verified checkout. Separate archived
processes only claim/defer or ACK; they have no model or Runner ports. This is
not an independent dependency install, production deployment or archived load.
"""
import asyncio
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import zipfile

import pytest

from src.application.performance.ai_stream_load import ai_stream_performance_material_schemas
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.framework_release_archive import archive_release, restore_release, verify_release
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import live
from tests.test_ai_stream_controlled_case import (
    test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
)
from tests.test_ai_stream_worker_capabilities import database_facts
from tests.test_framework_chat_models import TRANSPORTS


OLD = "1322142078763c7021247c29e485f8a7a38a4838"
SDK = "f9df42068902a377f0df4ccd9ddbb475036f5655"
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def sdk_releases(tmp_path_factory):
    store = tmp_path_factory.mktemp("sdk-source-releases")
    releases = {}
    for name, revision in (("old", OLD), ("sdk", SDK)):
        reference = archive_release(ROOT, store, revision=revision)
        destination = store / (name + "-source")
        manifest = restore_release(store, reference, destination)
        releases[name] = (destination, reference, manifest)
    return store, releases


@pytest.fixture(scope="module")
def producer_release(sdk_releases):
    # Keep both immutable historical inputs forever. The live original graph
    # runs current committed code, so pin its actual release separately rather
    # than making every future source revision pretend to be the SDK baseline.
    store, releases = sdk_releases
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
        capture_output=True, check=True, text=True).stdout.strip()
    if revision == releases["sdk"][1].source_revision:
        return sdk_releases
    reference = archive_release(ROOT, store, revision=revision)
    destination = store / "producer-source"
    manifest = restore_release(store, reference, destination)
    return store, {"old": releases["old"], "sdk": (destination, reference, manifest)}


WORKER = r'''
import asyncio, dataclasses, hashlib, json, pathlib, sys
root = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root / 'Agent_Server'))
data = json.loads(sys.stdin.buffer.read())

async def work():
    from src.core.config import Settings
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.redis_task_worker import RedisTaskWorker
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.postgres_agent_task_store import PostgresAgentTaskStore
    from src.runtime.postgres_session_store import PostgresSessionStore
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore
    from src.application.runtime.tool_job_service import ToolJobService
    from src.runtime.framework_approval_projection import FrameworkApprovalProjection
    from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
    from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
    from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
    from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
    from src.runtime.controlled_case_settlement import ControlledCaseSettlements
    from src.runtime.task_deferred import TaskDeferred

    caps = FrameworkWorkerCapabilities.from_release(pathlib.Path(data['store']), data['reference'], deepagents_available=True)
    registered = json.loads((root / 'release/formats.json').read_text(encoding='utf-8'))
    result = {'sdk_format_registered': 'ai_stream_performance_materials' in registered,
        'sdk_execution_available': getattr(caps, 'ai_stream_load_available', False),
        'source_revision': caps.release_reference.source_revision,
        'archive_sha256': caps.release_reference.archive_sha256}
    if data['mode'] == 'inventory':
        from src.application.performance.ai_stream_load import AIStreamLoadPlan, AIStreamLoadReference
        from src.schemas.report import ReportHistoryIndexResult
        assert registered['ai_stream_performance_materials'] == {'load_plan': AIStreamLoadPlan.model_json_schema(),
            'load_reference': AIStreamLoadReference.model_json_schema(), 'history_index_result': ReportHistoryIndexResult.model_json_schema()}
        from src.application.performance.ai_stream_history import prepare_ai_stream_history
        from src.schemas.tool_job import ToolJobRecord
        measured = bytes.fromhex(data['measurement_hex'])
        job = ToolJobRecord.model_validate(data['job'])
        before = job.model_dump_json()
        row = prepare_ai_stream_history(job, measured, project_id=data['project_id'])
        assert job.model_dump_json() == before
        result.update(history_run_id=row['run_id'], history_source=row['source_kind'],
            measurement_sha256=hashlib.sha256(measured).hexdigest(), metrics=row['metrics'])
    else:
        settings = Settings.model_validate(data['settings'])
        assert settings.database.postgres_agent_task_table.startswith('agent_test_')
        assert settings.database.postgres_tool_job_table.startswith('ai_load_job_')
        assert data['stream'].startswith(data['prefix'] + ':')
        store = PostgresSessionStore(settings)
        tasks = PostgresAgentTaskStore(settings, store)
        projection = FrameworkApprovalProjection(settings, sessions=store, jobs=ToolJobService(PostgresToolJobStore(settings)))
        continuation = ControlledCaseApprovalContinuations(ControlledCaseApprovalSubmission(ControlledCaseApprovalWaits(tasks, projection=projection)))
        if data['mode'] == 'ack':
            caps = dataclasses.replace(caps, **{f.name: False for f in dataclasses.fields(caps)
                if f.name.endswith('_available') and f.name.startswith(('controlled_case_', 'ai_stream_'))})
        else:
            caps = caps.with_controlled_case_execution(enabled=True, governed_tools_enabled=True)
        result.update(processed=0, seen=0, reasons=[], receipt_sha256=None)
        queue = RedisTaskQueue(settings.database.redis_url, stream=data['stream'], group='sdk-release-compatibility')
        await queue.connect()
        async def handle(item):
            result['seen'] += 1
            result.update(message_id=item.message_id, retry_count=item.retry_count)
            try:
                if data['mode'] == 'ack':
                    receipt = await ControlledCaseSettlements(tasks).acknowledge_delivery(item.payload, capabilities=caps,
                        controlled_case_reader=ControlledCaseResultReader(tasks, approval_continuations=continuation, capabilities=caps))
                    result['receipt_sha256'] = receipt.receipt_sha256
                else:
                    await continuation.claim(item.payload, worker_id=data['consumer'], capabilities=caps)
                    raise AssertionError('A release without SDK execution ports acquired the original approval')
            except TaskDeferred as exc:
                result['reasons'].append(str(exc))
                raise
        try:
            result['processed'] = await RedisTaskWorker(queue, consumer=data['consumer'], handler=handle,
                block_ms=1, reclaim_idle_ms=1, max_retries=0).run_once()
        finally:
            await queue.close()
    paths = [pathlib.Path(m.__file__).resolve() for name,m in sys.modules.items()
        if name.startswith('src.') and getattr(m,'__file__',None)]
    assert paths and all(p.is_relative_to(root) for p in paths)
    result['all_source_modules_inside_archive'] = True
    return result

try:
    print(json.dumps(asyncio.run(work()), sort_keys=True))
except BaseException as exc:
    import traceback
    print(json.dumps({'error_type':type(exc).__name__, 'frames':[{'file':pathlib.Path(f.filename).name,
        'line':f.lineno,'function':f.name} for f in traceback.extract_tb(exc.__traceback__)]}), file=sys.stderr)
    raise SystemExit(1) from None
'''


async def run_archived(sdk_releases, name, data, tmp_path, label):
    store, releases = sdk_releases
    source, reference, _ = releases[name]
    payload = {**data, "store": str(store), "reference": reference.model_dump(mode="json")}
    result = await asyncio.to_thread(subprocess.run, [sys.executable, "-I", "-B", "-c", WORKER, str(source)],
        input=json.dumps(payload).encode("utf-8"), cwd=source, capture_output=True, timeout=180)
    (tmp_path / (label + ".stdout")).write_bytes(result.stdout)
    (tmp_path / (label + ".stderr")).write_bytes(result.stderr)
    assert result.returncode == 0, f"Archived {label} failed; see preserved stdout/stderr"
    value = json.loads(result.stdout)
    assert value["all_source_modules_inside_archive"] and value["source_revision"] == reference.source_revision
    return value


@pytest.mark.asyncio
async def test_exact_sdk_archive_preserves_bytes_formats_defaults_and_original_measurement(sdk_releases, tmp_path):
    from tests.test_ai_stream_history import original_job

    store, releases = sdk_releases
    original_sha = {}
    for name, (source, reference, manifest) in releases.items():
        assert verify_release(store, reference) == manifest
        archive_path = store / (reference.archive_sha256 + ".zip")
        original_sha[name] = hashlib.sha256(archive_path.read_bytes()).hexdigest()
        with zipfile.ZipFile(archive_path) as archive:
            formats = json.loads(archive.read("release/formats.json"))
            if name == "old":
                assert "ai_stream_performance_materials" not in formats
                assert "ai_stream_load_available" not in manifest.environment["worker_capabilities"]
            else:
                current = ai_stream_performance_material_schemas()
                # The fixed §496 artifact predates exactly this SLA extension;
                # compare every old field, not today's enlarged schema to itself.
                legacy = {key: deepcopy(current[key]) for key in (
                    "load_plan", "load_reference", "history_index_result")}
                legacy["load_plan"]["properties"].pop("sla")
                legacy["load_plan"]["$defs"].pop("AIStreamSLA")
                legacy["load_plan"]["$defs"]["AIStreamLoadStage"]["properties"].pop("duration_seconds")
                assert formats["ai_stream_performance_materials"] == legacy
                assert "sla" in current["load_measurement"]["properties"]
                assert "scope" in current["sla_result"]["properties"]
                assert manifest.environment["worker_capabilities"]["ai_stream_load_available"] is False
            assert not any(".env" in entry or "/data/" in entry or "__pycache__" in entry for entry in archive.namelist())
        for path, descriptor in manifest.files.items():
            assert hashlib.sha256((source / path).read_bytes()).hexdigest() == descriptor.sha256
    old, new = releases["old"][2].environment, releases["sdk"][2].environment
    assert old["dependencies"] == new["dependencies"]
    assert old["worker_capabilities"]["runtime_version"] == new["worker_capabilities"]["runtime_version"]
    assert old["worker_capabilities"]["dependency_lock_sha256"] == new["worker_capabilities"]["dependency_lock_sha256"]
    job, measurement, project = original_job()
    result = await run_archived(sdk_releases, "sdk", {"mode": "inventory", "job": job.model_dump(mode="json"),
        "measurement_hex": measurement.hex(), "project_id": project}, tmp_path, "sdk-inventory")
    assert result["sdk_format_registered"] and result["sdk_execution_available"] is False
    assert result["history_run_id"] == job.id and result["history_source"] == "ai_stream_sdk"
    assert result["measurement_sha256"] == hashlib.sha256(measurement).hexdigest()
    assert result["metrics"] == job.output_payload["metrics"]
    assert all(hashlib.sha256((store / (r[1].archive_sha256 + ".zip")).read_bytes()).hexdigest() == original_sha[name]
        for name,r in releases.items())
    (tmp_path / "sdk-release-inventory.json").write_text(json.dumps({"references": {name:r[1].model_dump() for name,r in releases.items()},
        "measurement_sha256": result["measurement_sha256"], "result": result}, default=str, indent=2), encoding="utf-8")


def test_live_producer_pins_current_commit_without_replacing_historical_inputs(sdk_releases, producer_release):
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
        capture_output=True, check=True, text=True).stdout.strip()
    assert producer_release[1]["sdk"][1].source_revision == revision
    assert sdk_releases[1]["sdk"][1].source_revision == SDK
    assert sdk_releases[1]["old"][1].source_revision == OLD
    assert producer_release[1]["old"] == sdk_releases[1]["old"]


@live
@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
async def test_archived_releases_defer_original_sdk_approval_then_ack_same_terminal(formal_harness, producer_release, tmp_path, transport):
    store, releases = producer_release
    caps = FrameworkWorkerCapabilities.from_release(store, releases["sdk"][1], deepagents_available=True)
    caps = caps.with_controlled_case_execution(enabled=True, governed_tools_enabled=True)
    assert not caps.ai_stream_load_available
    captured = {}
    stream, queue = formal_harness.prefix + ":sdk-release-compatibility", None
    try:
        queue = RedisTaskQueue(formal_harness.settings.database.redis_url, stream=stream, group="sdk-release-compatibility")
        await queue.connect()
        async def before(p):
            assert p.s.binding.release_reference == releases["sdk"][1]
            captured["before"] = database_facts(p.s, include_tool_jobs=True)
            captured["delivery"] = deepcopy(p.delivery)
            captured["settings"] = p.h.settings.model_dump(mode="json")
            captured["prefix"] = p.s.h.prefix
            await queue.enqueue(p.delivery)
            entries = await queue._client.xrange(stream)
            for name, reason in (("old", "framework_release_artifact_unavailable"), ("sdk", "framework_ai_stream_load_unavailable")):
                value = await run_archived(producer_release, name, {"mode":"claim", "settings":captured["settings"],
                    "prefix":captured["prefix"], "stream":stream, "consumer":"sdk-release-" + name}, tmp_path, name + "-claim")
                assert value["processed"] == 0 and value["seen"] == 1 and value["reasons"] == [reason]
                assert value["message_id"] == entries[0][0] and value["retry_count"] == 0
                assert database_facts(p.s, include_tool_jobs=True) == captured["before"] and len(p.sends) == 1
                assert (await queue._client.xpending(stream, queue.group))["pending"] == 1
                assert await queue._client.xrange(stream) == entries
                assert await queue._client.xlen(stream + ":dead_letter") == 0
                captured[name] = value
        async def after(p):
            stable = database_facts(p.s, include_tool_jobs=True)
            data = {"mode":"ack", "settings":captured["settings"], "prefix":captured["prefix"], "stream":stream,
                "consumer":"sdk-release-ack"}
            value = await run_archived(producer_release, "sdk", data, tmp_path, "sdk-ack")
            assert value["processed"] == value["seen"] == 1 and value["reasons"] == []
            assert value["receipt_sha256"] == p.settlement_receipt.receipt_sha256
            assert value["message_id"] == captured["old"]["message_id"]
            assert not await queue.pending() and database_facts(p.s, include_tool_jobs=True) == stable
            assert await queue._client.xlen(stream + ":dead_letter") == 0 and len(p.sends) == 5
            captured["ack"] = value
            await queue.enqueue(captured["delivery"])
            duplicate = await run_archived(producer_release, "sdk", {**data,"consumer":"sdk-release-duplicate"}, tmp_path, "sdk-duplicate")
            assert duplicate["processed"] == duplicate["seen"] == 1 and duplicate["receipt_sha256"] == value["receipt_sha256"]
            assert not await queue.pending() and database_facts(p.s, include_tool_jobs=True) == stable
            assert len(p.sends) == 5
            (tmp_path / "sdk-release-compatibility.json").write_text(json.dumps({"transport":transport,
                "binding_release":p.s.binding.release_reference.model_dump(), "old":captured["old"], "sdk":captured["sdk"],
                "ack":value,"duplicate":duplicate,"provider_calls":len(p.sends),
                "settlement":p.settlement_receipt.model_dump(mode="json")}, default=str, indent=2), encoding="utf-8")
        await run_formal(formal_harness, tmp_path, transport, "approved", release_capabilities=caps,
            before_approval_claim=before, after_approved=after)
    finally:
        if queue is not None:
            await queue.close()
            await formal_harness.redis.delete(stream, stream + ":dead_letter")
