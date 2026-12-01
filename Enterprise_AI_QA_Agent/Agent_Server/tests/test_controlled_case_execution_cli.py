"""Formal controlled-case execution through independent production CLIs.

PostgreSQL/MySQL/RustFS are isolated for each test, Redis is an explicitly
owned local test service, and both model and business HTTP stay on loopback.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
from copy import deepcopy
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis

from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.infrastructure.storage_utils import make_json_safe
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.core.config import FrameworkMessageSubmissionPolicy
from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.framework_model_call import FrameworkModelCallRecord
from src.schemas.run_management import TestRunRecord as RunRecord
from src.schemas.settings import ModelConfigUpdateRequest
from src.schemas.tool_job import ToolArtifactRecord, ToolJobRecord, ToolJobStatus
from tests.test_execution_worker_cli import (
    child_environment,
    configure_live_rustfs,
    controlled_case_content,
    controlled_http,
    free_port,
    isolated_runtime,
    wait_api,
)
from tests.test_framework_release_binding import current_source_release
from tests.test_framework_postgres_backup import postgres_commands
from tests.test_framework_mysql_backup import mysql_tools
from tests.framework_backup_trial import restore_maintenance_settings
from tests.test_code_review_execution_cli import (
    kill_review_at_gate, review_sql_gate, wait_review_expiry, wait_review_gate,
)


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires isolated PostgreSQL/MySQL/RustFS, an explicitly configured test Redis, and owned API/Worker processes",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["complete", "settlement_rollback", "stop_before_admission", "database_restore", "completed_database_restore", "redis_database_restore", "mysql_redis_database_restore"])
async def test_formal_case_runs_through_production_api_and_agent_v2_cli(
    tmp_path, current_source_release, boundary, request,
    *, runtime_factory=isolated_runtime, object_bucket=None, worker_stream=None, stream_observer_url=None,
    maintenance_settings=None, restored_runtime_factory=None,
):
    redis_url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL", "").strip()
    assert redis_url, "isolated Redis must be supplied by the test environment"
    restore_commands = request.getfixturevalue("postgres_commands") if boundary in {
        "database_restore", "completed_database_restore", "redis_database_restore", "mysql_redis_database_restore"} else None
    restore_mysql_tools = request.getfixturevalue("mysql_tools") if boundary == "mysql_redis_database_restore" else None

    async with controlled_http(tmp_path, planning_model=True) as (business, model_calls, effects, orders, actual_id, model_errors):
        async with runtime_factory(tmp_path, redis_url=redis_url) as (
            settings, processes, run_queue, objects, owned_objects,
        ):
            maintenance = maintenance_settings if maintenance_settings is not None else settings
            release_store, release_reference = current_source_release
            reference_path = tmp_path / "verified-release-reference.json"
            reference_path.write_text(release_reference.model_dump_json(), encoding="utf-8")

            settings.orchestration.agent_task_v2_stream = worker_stream or "qa:test:" + uuid4().hex + ":formal:v2"
            settings.orchestration.agent_task_v2_consumer_group = "formal-case-" + uuid4().hex[:16]
            settings.orchestration.redis_task_block_ms = 100
            settings.orchestration.redis_task_reclaim_idle_ms = 1000
            settings.orchestration.turn_execution_lease_seconds = 20
            settings.orchestration.turn_execution_heartbeat_seconds = 2
            settings.orchestration.resource_default_lease_seconds = 20
            configure_live_rustfs(settings)
            settings.storage.rustfs_bucket = object_bucket or "formal-" + uuid4().hex[:20]
            settings.deep_agents.enabled = True
            settings.deep_agents.checkpoint_enabled = True
            settings.deep_agents.governed_tools_enabled = True
            settings.deep_agents.controlled_case_execution_enabled = True
            settings.deep_agents.new_turns_enabled = True
            settings.deep_agents.pilot_mode_keys = ["api_testing"]
            settings.deep_agents.controlled_case_submission_policy = FrameworkMessageSubmissionPolicy(
                checkpoint_namespace="formal-case-cli:v2",
                max_calls=8,
                max_tokens=1_000_000,
                deadline_seconds=900,
            )
            settings.deep_agents.release_store = release_store
            settings.deep_agents.release_reference = reference_path
            processes.env = child_environment(settings)

            models = MySQLModelConfigStore(settings)
            models.initialize()
            model = models.upsert(ModelConfigUpdateRequest(
                model_name="controlled-formal-cli",
                provider="openai",
                transport="openai_chat_completions",
                base_url=business + "/v1",
                api_key=uuid4().hex,
                is_active=True,
                use_provider_defaults=False,
                capability_overrides=ModelCapabilitiesOverride(streaming=False),
                max_output_tokens=4096,
            ))

            api_port = free_port()
            api_args = ("-m", "uvicorn", "src.main:app", "--host", "127.0.0.1", "--port", str(api_port))
            api = processes.start("formal-case-api", *api_args)
            v2_queue = RedisTaskQueue(
                settings.database.redis_url,
                stream=settings.orchestration.agent_task_v2_stream,
                group=settings.orchestration.agent_task_v2_consumer_group,
                socket_timeout_seconds=1,
            )
            await v2_queue.connect()
            restore_stack = AsyncExitStack()
            restore_evidence = None
            session_events = None

            async def enter_restored_runtime(selected):
                if restored_runtime_factory is None:
                    return selected
                runtime = await restore_stack.enter_async_context(restored_runtime_factory(selected, processes))
                processes.env = child_environment(runtime)
                return runtime

            try:
                async with httpx.AsyncClient(
                    base_url=f"http://127.0.0.1:{api_port}/api/v1", timeout=60,
                ) as client:
                    await wait_api(client, api)

                    async def post(path, payload=None, status=200):
                        response = await client.post(path, json=payload)
                        expected = status if isinstance(status, tuple) else (status,)
                        assert response.status_code in expected, (
                            response.status_code, response.text, model_errors,
                        )
                        return response.json()

                    async def get(path):
                        response = await client.get(path)
                        assert response.status_code == 200, (response.status_code, response.text)
                        return response.json()

                    async def assert_drained(queue):
                        assert not await queue.pending()
                        probe = Redis.from_url(stream_observer_url or settings.database.redis_url, decode_responses=True)
                        try:
                            groups = await probe.xinfo_groups(queue.stream)
                            group, = [row for row in groups if row["name"] == queue.group]
                            stream = await probe.xinfo_stream(queue.stream)
                            assert group["last-delivered-id"] == stream["last-generated-id"], (group, stream)
                            assert await probe.xlen(queue.stream + ":dead_letter") == 0
                        finally:
                            await probe.aclose()

                    async def verify_model_objects(ledger, *, expected_count=16):
                        verified = {}
                        retained_objects = tmp_path / "verified-model-objects"
                        retained_objects.mkdir(exist_ok=True)
                        for row in ledger:
                            call = FrameworkModelCallRecord.model_validate(row)
                            assert call.request is not None and call.settled_response_id is not None
                            assert call.settled_response_id in {value.observation_id for value in call.response_observations}
                            wire, = call.wire_observations
                            assert wire.request is not None and wire.response is not None
                            assert wire.response_complete and wire.response_status_code == 200
                            assert not wire.request_body_truncated and not wire.response_body_truncated
                            for reference in [call.request, *[value.response for value in call.response_observations],
                                wire.request, wire.response]:
                                owned_objects.append(reference.storage_uri)
                                raw = (await objects.read_object_uri(reference.storage_uri))["content"]
                                assert len(raw) == reference.size_bytes and hashlib.sha256(raw).hexdigest() == reference.sha256
                                (retained_objects / reference.sha256).write_bytes(raw)
                                verified[reference.storage_uri] = reference.model_dump(mode="json")
                        assert len(verified) == expected_count
                        return verified

                    project = await post("/projects", {
                        "project_key": "formal-" + uuid4().hex,
                        "name": "受控正式执行 CLI",
                        "base_url": business,
                    }, 201)
                    source = tmp_path / "formal-case-source.md"
                    source.write_text(
                        f"# 订单查询\nPOST {business}/orders 创建订单并返回 order.id。\n"
                        f"GET {business}/orders/{{id}} 查询订单返回完整 JSON。\n"
                        f"DELETE {business}/orders/{{id}} 删除本次订单。\n",
                        encoding="utf-8",
                    )
                    document = await post("/registry/api-docs/upload", {
                        "project_id": project["id"],
                        "filename": source.name,
                        "content_base64": base64.b64encode(source.read_bytes()).decode("ascii"),
                    }, 200)
                    owned_objects.append(document["storage_uri"])
                    stored_document = await objects.read_object_uri(document["storage_uri"])
                    assert stored_document["content"] == source.read_bytes()

                    case = await post(f"/projects/{project['id']}/test-cases", {
                        "case_key": "formal-order-query",
                        "title": "查询订单完整响应",
                        "mode_key": "api_testing",
                        "case_type": "json",
                        "content_json": controlled_case_content(business),
                        "execution_notes": "执行冻结用例并按模型回执逐字段核对实际 HTTP 证据。",
                        "source_refs": [{"source_type": "api_doc", "source_id": document["id"]}],
                        "model_key": "manual",
                        "prompt_version": "manual-v1",
                        "skill_versions": {"manual": "v1"},
                        "generation_metadata": {"template": {"writing_guidance": "DO-NOT-INJECT-TEMPLATE"}},
                    }, 201)
                    case_id = case["case"]["id"]
                    await post(f"/test-cases/{case_id}/submit-review", {})
                    await post(f"/test-cases/{case_id}/activate", {})

                    plan = await post(f"/projects/{project['id']}/case-plans", {
                        "objective": "创建、查询并清理订单，核对冻结用例期望",
                        "model_key": model.key,
                        "candidate_case_ids": [case_id],
                    }, 201)
                    assert plan["status"] == "planned", plan
                    # Project.base_url describes the project; it is not target
                    # authorization. Provision the already authorized loopback
                    # fixture through an owned parent Session's server store,
                    # never through model/client context or a policy bypass.
                    parent = await post("/sessions", {"title": "Authorized formal loopback trial",
                        "project_id": project["id"], "mode_key": "api_testing"})
                    parent_id = parent["id"]
                    from src.runtime.postgres_session_store import PostgresSessionStore

                    trusted_scope = {"project_url": business}
                    assert await PostgresSessionStore(settings).mutate_metadata(parent_id,
                        lambda metadata: metadata.update(resource_scope=trusted_scope, environment="testing"))
                    authorized = await get("/sessions/" + parent_id)
                    assert authorized["project_id"] == project["id"]
                    assert authorized["metadata"]["resource_scope"] == trusted_scope
                    launched = await post(f"/projects/{project['id']}/case-plans/{plan['id']}/runs", {
                        "creation_key": "formal-cli-" + uuid4().hex,
                        "mode_key": "api_testing",
                        "session_id": parent_id,
                    }, 201)
                    run_id = launched["run"]["id"]
                    item = launched["items"][0]

                    assert await PostgresTaskOutbox(settings).relay_once(run_queue, limit=1) == 1
                    initial_worker = processes.start(
                        "formal-case-run-worker", "-m", "src.cli.run_redis_worker",
                        "--once", "--worker-id", "formal-run-worker",
                    )
                    assert await processes.wait(initial_worker, timeout=180) == 0
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute(f"SELECT id,operation,status,attempt_no,runtime_binding FROM "
                            f"{settings.database.postgres_agent_task_table} WHERE run_id=%s AND run_item_id=%s",
                            (run_id, item["id"]))
                        initial_tasks = [dict(row) for row in cur.fetchall()]
                    assert len(initial_tasks) == 1, initial_tasks
                    initial_task, = initial_tasks
                    session_events = "qa:session:" + initial_task["runtime_binding"]["session_id"] + ":events"
                    assert initial_task["operation"] == "case_execute" and initial_task["status"] == "queued"
                    assert initial_task["attempt_no"] == 0 and initial_task["runtime_binding"]["runtime_kind"] == "langgraph"
                    assert len(model_calls) == 1 and effects == [], (model_calls, effects)

                    completed = None
                    approved_ids = []
                    lost_task_id = None
                    retained = None
                    lost_identity = None

                    def task_hashes(*, original_only=False):
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table} WHERE run_item_id=%s ORDER BY id", (item["id"],))
                            rows = [dict(row) for row in cur.fetchall()]
                            if original_only:
                                rows = [row for row in rows if row["id"] == lost_task_id]
                                assert len(rows) == 1
                                cur.execute(f"SELECT * FROM {settings.database.postgres_agent_attempt_table} WHERE task_id=%s ORDER BY id", (lost_task_id,))
                                rows += [dict(row) for row in cur.fetchall()]
                                cur.execute(f"SELECT * FROM {settings.database.postgres_agent_task_table}_runtime WHERE binding_id=%s", (initial_task["runtime_binding"]["binding_id"],))
                                rows += [dict(cur.fetchone())]
                            return hashlib.sha256(json.dumps(rows, sort_keys=True, default=str).encode()).hexdigest()

                    def original_rows():
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT record FROM {settings.database.postgres_test_run_attempt_table} WHERE run_item_id=%s", (item["id"],))
                            attempt, = [row["record"] for row in cur.fetchall()]
                            checkpoint = attempt["checkpoint_payload"]
                            cur.execute(f"SELECT * FROM {settings.database.postgres_snapshot_table} WHERE session_id=%s ORDER BY id", (initial_task["runtime_binding"]["session_id"],))
                            snapshots = make_json_safe([dict(row) for row in cur.fetchall()])
                            cur.execute(f"SELECT record FROM {settings.database.postgres_agent_task_table}_model_call WHERE binding_id=%s ORDER BY record->>'created_at'", (initial_task["runtime_binding"]["binding_id"],))
                            calls = [row["record"] for row in cur.fetchall()]
                            native = {}
                            for table in ("checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes"):
                                cur.execute(f"SELECT to_jsonb(t) AS original FROM {settings.deep_agents.checkpoint_schema}.{table} t ORDER BY to_jsonb(t)::text")
                                native[table] = [row["original"] for row in cur.fetchall()]
                            return {"checkpoint": checkpoint, "snapshots": snapshots, "model_ledger": calls, "native": native}

                    def stored_session_sha256():
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(f"SELECT to_jsonb(t) AS original FROM {settings.database.postgres_session_table} t WHERE id=%s",
                                (initial_task["runtime_binding"]["session_id"],))
                            return hashlib.sha256(json.dumps(cur.fetchone()["original"], sort_keys=True).encode()).hexdigest()

                    session_observations = []

                    def assert_session_unchanged(actual, expected):
                        # The public read model deliberately stamps each read
                        # with statement_timestamp (framework_approval_read_model).
                        # Preserve both raw responses and check every persisted
                        # Session column separately; this is no durable timestamp.
                        session_observations.append({"expected": expected, "actual": actual})
                        (tmp_path / "session-observations.json").write_text(json.dumps(session_observations,
                            ensure_ascii=False, indent=2), encoding="utf-8")
                        compared = deepcopy(actual)
                        assert len(actual["framework_approval_progress"]) == len(expected["framework_approval_progress"])
                        for new, previous in zip(compared["framework_approval_progress"], expected["framework_approval_progress"], strict=True):
                            for item in (new, previous):
                                assert datetime.fromisoformat(item["observed_at"].replace("Z", "+00:00")).utcoffset() == timezone.utc.utcoffset(None)
                            assert new["approval_id"] == previous["approval_id"]
                            new["observed_at"] = previous["observed_at"]
                        assert compared == expected

                    for step in range(10):
                        published = await PostgresTaskOutbox(settings).relay_once(v2_queue, limit=10)
                        detail = await get("/runs/" + run_id)
                        if detail["run"]["status"] in {"completed", "cancelled"}:
                            completed = detail
                            break
                        assert published == 1, (step, published, detail)
                        if published:
                            worker = processes.start(
                                f"formal-case-v2-{step}", "-m", "src.cli.run_agent_v2_worker",
                                "--once", "--worker-id", f"formal-v2-{step}",
                                "--release-store", str(release_store),
                                "--release-reference", str(reference_path),
                            )
                            assert await processes.wait(worker, timeout=300) == 0
                            detail = await get("/runs/" + run_id)
                        waiting = next((row for row in detail["items"] if row["status"] == "waiting_approval"), None)
                        if waiting is not None:
                            if boundary in {"database_restore", "redis_database_restore", "mysql_redis_database_restore"} and restore_evidence is None and len(approved_ids) == 2:
                                from tests.framework_backup_trial import restored_formal_database

                                assert [method for method, _ in effects] == ["POST", "GET"]
                                assert len(model_calls) == 4
                                persisted = original_rows()
                                assert len(persisted["model_ledger"]) == 3
                                assert all(row["phase"] == "completed" for row in persisted["model_ledger"])
                                if boundary == "mysql_redis_database_restore":
                                    # A historical local artifact is independent of this
                                    # Run's bound Jobs; preserve its real store/API path.
                                    local_path = Path(settings.storage.artifact_root_dir) / "historical" / "original.bin"
                                    local_path.parent.mkdir(parents=True)
                                    local_content = b"\x00historical-local-evidence\xff"
                                    local_path.write_bytes(local_content)
                                    local_id = "historical-" + uuid4().hex
                                    now = datetime.now(timezone.utc)
                                    historical_job = ToolJobRecord(id="job-" + local_id,
                                        session_id=initial_task["runtime_binding"]["session_id"], turn_id="historical-turn",
                                        trace_id="historical-archive", call_id="call-" + local_id,
                                        tool_key="historical-export", tool_name="Historical export", status=ToolJobStatus.completed,
                                        created_at=now, updated_at=now)
                                    job_store = PostgresToolJobStore(settings)
                                    await job_store.save_job(historical_job)
                                    await job_store.save_artifact(ToolArtifactRecord(id=local_id, tool_job_id=historical_job.id,
                                        session_id=historical_job.session_id, turn_id=historical_job.turn_id,
                                        trace_id=historical_job.trace_id, tool_key=historical_job.tool_key,
                                        artifact_type="historical_evidence", path=str(local_path), created_at=now))
                                    local_url = f"/sessions/{historical_job.session_id}/artifacts/{local_id}/content"
                                    original_download = await client.get(local_url)
                                    assert original_download.status_code == 200 and original_download.content == local_content
                                old_objects = await verify_model_objects(persisted["model_ledger"], expected_count=12)
                                old_tasks = task_hashes()
                                old_session = await get("/sessions/" + initial_task["runtime_binding"]["session_id"])
                                old_session_row = stored_session_sha256()
                                await processes.stop(api)
                                settings = restore_maintenance_settings(settings, maintenance)
                                if boundary == "mysql_redis_database_restore":
                                    from tests.framework_manifest_trial import restored_formal_manifest

                                    old_model = models.get_default_active()
                                    streams = [run_queue.stream, v2_queue.stream, settings.orchestration.agent_task_stream,
                                        *settings.orchestration.redis_task_outbox_streams.split(",")]
                                    redis_keys = [key for stream in streams for key in (stream, stream + ":dead_letter")]
                                    redis_keys.append("qa:session:" + initial_task["runtime_binding"]["session_id"] + ":events")
                                    pending, = await run_queue.pending()
                                    assert await v2_queue.pending() == []
                                    restore_evidence = await restore_stack.enter_async_context(restored_formal_manifest(
                                        settings, processes, tmp_path, producer_task_id=approved_ids[-1],
                                        session_id=initial_task["runtime_binding"]["session_id"],
                                        commands=restore_commands, mysql_tools=restore_mysql_tools, tables=[
                                            getattr(settings.database, field) for field in ("llm_model_table", "email_config_table",
                                                "channel_config_table", "sponsor_config_table", "application_config_table")],
                                        redis_keys=redis_keys, objects=objects, object_references=old_objects,
                                        object_buckets=(settings.storage.rustfs_bucket, settings.storage.rustfs_upload_safe_bucket)))
                                    models = MySQLModelConfigStore(settings)
                                    assert models.get_default_active() == old_model
                                    restored_pending, = await run_queue.pending()
                                    assert {key: value for key, value in restored_pending.items() if key != "time_since_delivered"} == {
                                        key: value for key, value in pending.items() if key != "time_since_delivered"}
                                    assert restored_pending["time_since_delivered"] >= pending["time_since_delivered"]
                                    assert await v2_queue.pending() == []
                                    assert restore_evidence["object_restore"] == {"created": 13, "existing": 0}
                                    assert restore_evidence["object_archive"]["object_count"] == 13
                                    assert restore_evidence["manifest_schema_version"] == 2
                                    assert restore_evidence["local_file_restore"] == {"created": 1, "existing": 0}
                                    assert local_path.read_bytes() == local_content
                                else:
                                    restore_evidence = await restore_stack.enter_async_context(restored_formal_database(
                                        settings, processes, tmp_path, commands=restore_commands))
                                if boundary == "redis_database_restore":
                                    from src.runtime.framework_redis_backup import backup_redis_keys, restore_redis_keys

                                    streams = [run_queue.stream, v2_queue.stream,
                                        settings.orchestration.agent_task_stream,
                                        *settings.orchestration.redis_task_outbox_streams.split(",")]
                                    redis_keys = [key for stream in streams for key in (stream, stream + ":dead_letter")]
                                    redis_keys.append("qa:session:" + initial_task["runtime_binding"]["session_id"] + ":events")
                                    assert all(key.startswith("qa:test:") or key == redis_keys[-1] for key in redis_keys)
                                    probe = Redis.from_url(settings.database.redis_url, decode_responses=False)
                                    try:
                                        before_dump = {key: await probe.dump(key) for key in redis_keys}
                                        before_expiry = {key: await probe.pexpiretime(key) for key in redis_keys}
                                        pending, = await run_queue.pending()
                                        assert pending["message_id"] and pending["times_delivered"] >= 1
                                        assert await v2_queue.pending() == []
                                        redis_archive = tmp_path / "private-formal-redis.zip"
                                        redis_reference = await backup_redis_keys(probe, redis_keys, redis_archive)
                                        await probe.delete(*redis_keys)
                                        assert not await probe.exists(*redis_keys)
                                        restored_keys = await restore_redis_keys(probe, redis_archive, redis_reference)
                                        assert restored_keys == {"created": sum(value is not None for value in before_dump.values()),
                                            "expired": 0, "absent": sum(value is None for value in before_dump.values())}
                                        assert {key: await probe.dump(key) for key in redis_keys} == before_dump
                                        assert {key: await probe.pexpiretime(key) for key in redis_keys} == before_expiry
                                        restored_pending, = await run_queue.pending()
                                        assert {key: value for key, value in restored_pending.items() if key != "time_since_delivered"} == {
                                            key: value for key, value in pending.items() if key != "time_since_delivered"}
                                        assert restored_pending["time_since_delivered"] >= pending["time_since_delivered"]
                                        assert await v2_queue.pending() == []
                                        restore_evidence.update(redis_archive=redis_reference.model_dump(mode="json"),
                                            redis_restore=restored_keys, original_run_delivery={key: value for key, value in pending.items()
                                                if key != "time_since_delivered"},
                                            original_redis_keys={key: {"sha256": hashlib.sha256(raw).hexdigest() if raw else None,
                                                "expire_at_ms": before_expiry[key]} for key, raw in before_dump.items()})
                                    finally:
                                        await probe.aclose()
                                settings = await enter_restored_runtime(settings)
                                assert original_rows() == persisted and task_hashes() == old_tasks
                                assert stored_session_sha256() == old_session_row
                                api = processes.start("formal-restored-api", *api_args)
                                await wait_api(client, api)
                                if boundary == "mysql_redis_database_restore":
                                    restored_download = await client.get(local_url)
                                    assert restored_download.status_code == 200 and restored_download.content == local_content
                                    restored_artifact = await PostgresToolJobStore(settings).get_artifact(local_id)
                                    assert restored_artifact.path == str(local_path)
                                    restore_evidence["local_artifact_download"] = {
                                        "status_code": restored_download.status_code, "original_path_equal": True,
                                        "sha256": hashlib.sha256(restored_download.content).hexdigest(),
                                        "size_bytes": len(restored_download.content),
                                    }
                                assert_session_unchanged(await get("/sessions/" + initial_task["runtime_binding"]["session_id"]), old_session)
                                assert stored_session_sha256() == old_session_row
                                assert await get("/runs/" + run_id) == detail
                                assert original_rows() == persisted and task_hashes() == old_tasks
                                assert await verify_model_objects(persisted["model_ledger"], expected_count=12) == old_objects
                                assert len(model_calls) == 4 and [method for method, _ in effects] == ["POST", "GET"]
                                restore_evidence.update(model_calls_at_restore=4, existing_tool_effects=2,
                                    verified_original_model_objects=list(old_objects.values()),
                                    run_id=run_id, run_item_id=item["id"], session_id=initial_task["runtime_binding"]["session_id"],
                                    original_tasks_sha256=old_tasks, original_session_sha256=old_session_row)
                            approved = await post("/run-items/" + waiting["id"] + "/approval", {
                                "approval_id": waiting["approval_id"],
                                "decision": "approved",
                            }, 202)
                            assert approved["task"]["operation"] == "case_approval"
                            approved_ids.append(approved["task"]["id"])
                            if boundary in {"settlement_rollback", "stop_before_admission"} and len(approved_ids) == 3:
                                assert await PostgresTaskOutbox(settings).relay_once(v2_queue, limit=10) == 1
                                async with review_sql_gate(maintenance, settings.database.postgres_event_table,
                                    "INSERT", "NEW.type='test_run.case_settled'") as blocker:
                                    worker = processes.start("formal-final-approval-killed", "-m", "src.cli.run_agent_v2_worker",
                                        "--once", "--worker-id", "formal-final-approval-killed",
                                        "--release-store", str(release_store), "--release-reference", str(reference_path))
                                    observed = await wait_review_gate(maintenance, worker, blocker, timeout_seconds=300)
                                    retained = original_rows()
                                    assessment = retained["checkpoint"]["assessment"]
                                    assert assessment["task_id"] == approved["task"]["id"]
                                    assert assessment["completion"]["status"] == "passed"
                                    assert assessment["verification_results"] and all(row["evidence"] for row in assessment["verification_results"])
                                    assert len(retained["model_ledger"]) == 4 and all(row["phase"] == "completed" for row in retained["model_ledger"])
                                    assert len(model_calls) == 5 and [method for method, _ in effects] == ["POST", "GET", "DELETE"]
                                    assert (await get("/runs/" + run_id))["results"] == []
                                    await kill_review_at_gate(maintenance, processes, worker, observed, blocker)
                                lost_task_id = approved["task"]["id"]
                                assert original_rows() == retained
                                (tmp_path / "formal-before-settlement-loss.json").write_text(json.dumps({
                                    "scope": "assessment committed; atomic formal settlement rolled back after owned CLI kill",
                                    "lost_task_id": lost_task_id, "assessment": assessment,
                                    "snapshots": retained["snapshots"], "model_ledger": retained["model_ledger"], "native": retained["native"],
                                    "tool_effects": effects}, ensure_ascii=False, indent=2), encoding="utf-8")
                                await wait_review_expiry(settings, initial_task["runtime_binding"]["session_id"])
                                if boundary == "stop_before_admission":
                                    async with review_sql_gate(maintenance, settings.database.postgres_event_table,
                                        "INSERT", "NEW.type='test_run.case_settlement_admitted'") as blocker:
                                        recovery = processes.start("formal-admission-killed", "-m", "src.cli.run_agent_v2_worker",
                                            "--once", "--worker-id", "formal-admission-killed",
                                            "--release-store", str(release_store), "--release-reference", str(reference_path))
                                        observed = await wait_review_gate(maintenance, recovery, blocker)
                                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                                            cur.execute(f"SELECT status,attempt_no,error_code FROM {settings.database.postgres_agent_task_table} WHERE id=%s", (lost_task_id,))
                                            assert dict(cur.fetchone()) == dict(status="recovery_required", attempt_no=1, error_code="execution_owner_expired")
                                        lost_identity = task_hashes(original_only=True)
                                        assert original_rows() == retained
                                        await kill_review_at_gate(maintenance, processes, recovery, observed, blocker)
                                    current_session_id = initial_task["runtime_binding"]["session_id"]
                                    stopped = await post("/sessions/" + current_session_id + "/interrupt",
                                        {"reason": "Stop before formal settlement admission.", "source": "user"}, 200)
                                    assert stopped["control_state"] == "interrupted" and not stopped["is_resumable"]
                                    baseline_tasks = task_hashes()
                                    stopped_session_sha256 = stored_session_sha256()
                                    events = await get("/sessions/" + current_session_id + "/events/history?limit=500")
                                    stop_event, = [row for row in events if row["type"] == "runtime.interrupt_requested"
                                        and row["payload"].get("scope") == "controlled_case_recovery_settlement_only"]
                                    assert stop_event["payload"]["task_id"] == lost_task_id
                                    assert stop_event["payload"]["binding_id"] == initial_task["runtime_binding"]["binding_id"]
                                    assert stop_event["payload"]["owner_revoked"] is False and stop_event["payload"]["automatic_resume"] is False
                                    repeated = await post("/sessions/" + current_session_id + "/interrupt",
                                        {"reason": "Repeated stop must remain read only.", "source": "user"}, 200)
                                    assert_session_unchanged(repeated, stopped)
                                    assert stored_session_sha256() == stopped_session_sha256
                                    uncompleted = await get("/runs/" + run_id)
                                    assert uncompleted["results"] == [] and uncompleted["items"][0]["status"] == "running"
                                    for index in range(2):
                                        replay = processes.start("formal-stopped-replay-" + str(index), "-m", "src.cli.run_agent_v2_worker",
                                            "--once", "--worker-id", "formal-stopped-replay-" + str(index),
                                            "--release-store", str(release_store), "--release-reference", str(reference_path))
                                        assert await processes.wait(replay, timeout=180) == 0
                                        assert len(await v2_queue.pending()) == 1
                                        assert_session_unchanged(await get("/sessions/" + current_session_id), stopped)
                                        assert stored_session_sha256() == stopped_session_sha256
                                        assert await get("/sessions/" + current_session_id + "/events/history?limit=500") == events
                                        assert await get("/runs/" + run_id) == uncompleted
                                        assert original_rows() == retained and task_hashes(original_only=True) == lost_identity
                                        assert task_hashes() == baseline_tasks
                                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                                        cur.execute(f"SELECT id FROM {settings.database.postgres_agent_task_table} WHERE operation='case_settle' AND run_item_id=%s", (item["id"],))
                                        assert cur.fetchall() == []
                                    assert await PostgresTaskOutbox(settings).relay_once(v2_queue, limit=10) == 0
                                    assert len(model_calls) == 5 and not model_errors and not orders
                                    assert [method for method, _ in effects] == ["POST", "GET", "DELETE"]
                                    verified = await verify_model_objects(retained["model_ledger"])
                                    queue_state = {}
                                    probe = Redis.from_url(stream_observer_url or settings.database.redis_url, decode_responses=True)
                                    try:
                                        for name, queue in (("agent", v2_queue), ("run", run_queue)):
                                            assert len(await queue.pending()) == 1
                                            group, = [row for row in await probe.xinfo_groups(queue.stream) if row["name"] == queue.group]
                                            stream = await probe.xinfo_stream(queue.stream)
                                            assert group["last-delivered-id"] == stream["last-generated-id"]
                                            assert await probe.xlen(queue.stream + ":dead_letter") == 0
                                            queue_state[name] = dict(pending=1, dead_letter=0,
                                                last_delivered_id=group["last-delivered-id"], last_generated_id=stream["last-generated-id"])
                                    finally:
                                        await probe.aclose()
                                    (tmp_path / "formal-stop-evidence.json").write_text(json.dumps({
                                        "scope": "real production API/independent CLIs and stores; local synthetic model and business HTTP; stopped settlement remains uncompleted",
                                        "boundary": boundary, "run_id": run_id, "run_item_id": item["id"], "lost_task_id": lost_task_id,
                                        "lost_producer_identity_sha256": lost_identity, "terminal_tasks_sha256": baseline_tasks,
                                        "assessment": assessment, "snapshots": retained["snapshots"], "model_ledger": retained["model_ledger"], "native": retained["native"],
                                        "model_calls": model_calls, "tool_effects": effects, "stop_event": stop_event,
                                        "events": events, "session": stopped, "run_detail": uncompleted, "queue_state": queue_state,
                                        "session_sha256": stopped_session_sha256, "session_observations": session_observations,
                                        "verified_model_objects": list(verified.values())}, ensure_ascii=False, indent=2), encoding="utf-8")
                                    return
                                recovery = processes.start("formal-loss-redelivery", "-m", "src.cli.run_agent_v2_worker",
                                    "--once", "--worker-id", "formal-loss-redelivery",
                                    "--release-store", str(release_store), "--release-reference", str(reference_path))
                                assert await processes.wait(recovery, timeout=180) == 0
                                with postgres_connect(settings) as conn, conn.cursor() as cur:
                                    cur.execute(f"SELECT id,status,attempt_no,parent_task_id FROM {settings.database.postgres_agent_task_table} WHERE run_item_id=%s AND operation='case_settle'", (item["id"],))
                                    successor, = cur.fetchall()
                                assert successor["status"] == "queued" and successor["attempt_no"] == 0 and successor["parent_task_id"] == lost_task_id
                                diagnostics, = [json.loads(line.split(" diagnostics=", 1)[1])
                                    for line in (tmp_path / "formal-loss-redelivery.stderr").read_text(encoding="utf-8").splitlines()
                                    if ": agent_case_settlement_admission_observed diagnostics=" in line]
                                assert diagnostics["task_id"] == lost_task_id and diagnostics["successor_task_id"] == successor["id"]
                                assert diagnostics["successor_status"] == "queued" and diagnostics["automatic_replay"] is False
                                assert original_rows() == retained and len(model_calls) == 5 and not orders
                                lost_identity = task_hashes(original_only=True)
                            continue
                        if detail["run"]["status"] in {"completed", "cancelled"}:
                            completed = detail
                            break
                        await asyncio.sleep(1.1)
                    assert completed is not None, await get("/runs/" + run_id)
                    if boundary in {"database_restore", "redis_database_restore", "mysql_redis_database_restore"}:
                        assert restore_evidence is not None, "The formal restore window was not exercised"
                        if boundary == "mysql_redis_database_restore":
                            assert restore_evidence["mysql_restore"]["original_tables"] == restore_evidence["mysql_restore"]["restored_tables"]
                    assert completed["run"]["status"] == "completed", completed
                    assert completed["items"][0]["status"] == "passed", completed
                    assert len(completed["results"]) == 1
                    result = completed["results"][0]
                    assert result["status"] == "passed" and result["actual"]["case_status"] == "passed", result
                    assert [method for method, _ in effects] == ["POST", "GET", "DELETE"], effects
                    assert not orders and actual_id
                    assert len(model_calls) == 5 and not model_errors, (model_calls, model_errors)
                    assert [row["phase"] for row in model_calls] == ["planning", *(["agent_operation"] * 3), "receipt"]
                    await assert_drained(v2_queue)
                    # The original TestRun delivery stays in the PEL while its
                    # formal Task is outstanding. Consume its terminal ACK via
                    # the real worker before testing a new duplicate delivery.
                    assert len(await run_queue.pending()) == 1
                    settled_effects = list(effects)
                    terminal = processes.start(
                        "formal-run-deferred-terminal", "-m", "src.cli.run_redis_worker",
                        "--once", "--worker-id", "formal-run-deferred-terminal",
                    )
                    assert await processes.wait(terminal, timeout=180) == 0
                    await assert_drained(run_queue)
                    assert await get("/runs/" + run_id) == completed
                    assert len(model_calls) == 5 and effects == settled_effects

                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT record FROM {settings.database.postgres_test_run_table} WHERE id=%s",
                            (run_id,),
                        )
                        saved_run = cur.fetchone()["record"]
                        cur.execute(
                            f"SELECT id,operation,status,attempt_no,result_status,runtime_binding,run_id,run_item_id "
                            f"FROM {settings.database.postgres_agent_task_table} WHERE run_id=%s AND run_item_id=%s ORDER BY sequence,id",
                            (run_id, item["id"]),
                        )
                        agent_tasks = cur.fetchall()
                        cur.execute(
                            f"SELECT id,tool_key,status,output_payload FROM {settings.database.postgres_tool_job_table} "
                            "WHERE metadata->>'run_id'=%s ORDER BY created_at,id",
                            (run_id,),
                        )
                        tool_jobs = cur.fetchall()
                    assert RunRecord.model_validate(saved_run).model_dump(mode="json") == completed["run"]
                    assert [row["operation"] for row in agent_tasks] == ["case_execute", *(["case_approval"] * 3), *(["case_settle"] if lost_task_id else [])], agent_tasks
                    assert all(row["status"] == ("recovery_required" if row["id"] == lost_task_id else "completed") and row["attempt_no"] == 1 for row in agent_tasks), agent_tasks
                    if retained is not None:
                        assert original_rows() == retained
                        assert task_hashes(original_only=True) == lost_identity
                        assessment = retained["checkpoint"]["assessment"]
                        assert {key: result[key] for key in assessment["completion"]} == assessment["completion"]
                    assert len(tool_jobs) == 3 and all(row["status"] == "completed" for row in tool_jobs), tool_jobs
                    assert all(row["tool_key"] == "api-test-runner" for row in tool_jobs)
                    binding = next(row["runtime_binding"] for row in agent_tasks if row["operation"] == "case_execute")
                    ledger_table = f"{settings.database.postgres_agent_task_table}_model_call"
                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute(f"SELECT record FROM {ledger_table} WHERE binding_id=%s ORDER BY record->>'created_at',attempt_id",
                            (binding["binding_id"],))
                        ledger = [row["record"] for row in cur.fetchall()]
                    assert len(ledger) == 4 and all(row["phase"] == "completed" for row in ledger), ledger
                    verified_objects = await verify_model_objects(ledger)

                    baseline_calls = len(model_calls)
                    baseline_effects = list(effects)
                    terminal_tasks = task_hashes()
                    if boundary == "completed_database_restore":
                        from tests.framework_backup_trial import restored_formal_database
                        from src.runtime.framework_object_backup import backup_framework_objects, restore_framework_objects

                        original_session = await get("/sessions/" + binding["session_id"])
                        session_sha256 = stored_session_sha256()
                        originals = original_rows()
                        await processes.stop(api)
                        settings = restore_maintenance_settings(settings, maintenance)
                        object_archive = tmp_path / "private-formal-objects.zip"
                        object_reference = await backup_framework_objects(objects, verified_objects.values(), object_archive)
                        restore_evidence = await restore_stack.enter_async_context(restored_formal_database(
                            settings, processes, tmp_path, commands=restore_commands))
                        settings = await enter_restored_runtime(settings)
                        assert await verify_model_objects(ledger) == verified_objects
                        for uri in verified_objects:
                            await objects.delete_object_uri(uri)
                            with pytest.raises(RuntimeError):
                                await objects.read_object_uri(uri)
                        restored_objects = await restore_framework_objects(objects, object_archive, object_reference)
                        assert restored_objects == {"created": 16, "existing": 0}
                        assert await restore_framework_objects(objects, object_archive, object_reference) == {
                            "created": 0, "existing": 16}
                        assert await verify_model_objects(ledger) == verified_objects
                        assert original_rows() == originals and task_hashes() == terminal_tasks
                        assert stored_session_sha256() == session_sha256
                        api = processes.start("formal-restored-completed-api", *api_args)
                        await wait_api(client, api)
                        assert await get("/runs/" + run_id) == completed
                        assert_session_unchanged(await get("/sessions/" + binding["session_id"]), original_session)
                        assert stored_session_sha256() == session_sha256
                        assert original_rows() == originals and task_hashes() == terminal_tasks
                        assert len(model_calls) == baseline_calls and effects == baseline_effects
                        restore_evidence.update(object_archive=object_reference.model_dump(mode="json"),
                            object_restore=restored_objects, original_model_objects=list(verified_objects.values()),
                            model_calls_at_restore=baseline_calls, existing_tool_effects=len(baseline_effects),
                            run_id=run_id, run_item_id=item["id"], result_id=result["id"], session_id=binding["session_id"],
                            original_tasks_sha256=terminal_tasks, original_session_sha256=session_sha256)
                    # Replay the initial wait ACK and the final settlement ACK;
                    # neither may claim another execution or regenerate assets.
                    replay_tasks = [agent_tasks[0], *([next(row for row in agent_tasks if row["id"] == lost_task_id)] if lost_task_id else []), agent_tasks[-1]]
                    for index, original in enumerate(replay_tasks):
                        with postgres_connect(settings) as conn, conn.cursor() as cur:
                            cur.execute(
                                f"SELECT payload FROM {settings.database.postgres_task_outbox_table} "
                                "WHERE stream=%s AND payload->>'task_id'=%s ORDER BY id LIMIT 1",
                                (settings.orchestration.agent_task_v2_stream, original["id"]),
                            )
                            delivery = cur.fetchone()["payload"]
                        await v2_queue.enqueue(delivery)
                        replay = processes.start(
                            f"formal-case-terminal-replay-{index}", "-m", "src.cli.run_agent_v2_worker",
                            "--once", "--worker-id", f"formal-terminal-replay-{index}",
                            "--release-store", str(release_store),
                            "--release-reference", str(reference_path),
                        )
                        assert await processes.wait(replay, timeout=180) == 0
                        await assert_drained(v2_queue)

                    with postgres_connect(settings) as conn, conn.cursor() as cur:
                        cur.execute(
                            f"SELECT payload FROM {settings.database.postgres_task_outbox_table} "
                            "WHERE stream=%s AND payload->>'run_id'=%s ORDER BY id LIMIT 1",
                            (settings.orchestration.redis_task_stream, run_id),
                        )
                        run_delivery = cur.fetchone()["payload"]
                    await run_queue.enqueue(run_delivery)
                    replay = processes.start(
                        "formal-run-terminal-replay", "-m", "src.cli.run_redis_worker",
                        "--once", "--worker-id", "formal-run-terminal-replay",
                    )
                    assert await processes.wait(replay, timeout=180) == 0
                    await assert_drained(run_queue)
                    assert await get("/runs/" + run_id) == completed
                    assert len(model_calls) == baseline_calls and effects == baseline_effects
                    assert task_hashes() == terminal_tasks
                    if retained is not None:
                        assert original_rows() == retained
                        assert task_hashes(original_only=True) == lost_identity

                    (tmp_path / "formal-cli-evidence.json").write_text(json.dumps({
                        "scope": "production API + TestRun Worker CLI + Agent v2 Worker CLI; isolated PostgreSQL/MySQL/RustFS/Redis; local synthetic model and business HTTP",
                        "boundary": boundary,
                        "target_authorization": {"source": "owned_parent_session_server_metadata",
                            "session_id": parent_id, "project_id": project["id"], "scope": trusted_scope},
                        "database_restore": restore_evidence,
                        "lost_task_id": lost_task_id,
                        "lost_producer_identity_sha256": lost_identity,
                        "terminal_tasks_sha256": terminal_tasks,
                        "run_id": run_id,
                        "run_item_id": item["id"],
                        "agent_tasks": [{key: row[key] for key in ("id", "operation", "status", "attempt_no", "result_status")}
                            for row in agent_tasks],
                        "model_calls": model_calls,
                        "tool_effects": effects,
                        "tool_job_ids": [row["id"] for row in tool_jobs],
                        "model_ledger": ledger,
                        "verified_model_objects": list(verified_objects.values()),
                        "result_id": result["id"],
                        "terminal_replay_additional_model_calls": 0,
                        "terminal_replay_additional_effects": 0,
                    }, ensure_ascii=False, indent=2), encoding="utf-8")
            finally:
                try:
                    await v2_queue.close()
                    cleanup = Redis.from_url(settings.database.redis_url)
                    try:
                        owned_keys = [
                            settings.orchestration.agent_task_v2_stream,
                            settings.orchestration.agent_task_v2_stream + ":dead_letter",
                        ]
                        if session_events is not None:
                            owned_keys.append(session_events)
                        await cleanup.delete(*owned_keys)
                        if session_events is not None:
                            assert not await cleanup.exists(session_events)
                    finally:
                        await cleanup.aclose()
                finally:
                    await restore_stack.aclose()
