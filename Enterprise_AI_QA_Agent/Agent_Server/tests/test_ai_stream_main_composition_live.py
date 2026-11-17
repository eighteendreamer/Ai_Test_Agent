"""Exact committed SDK release through real restored main/CLI lifecycle.

Uses the installed Python/dependencies and owned databases/Redis streams. No
production provider is replaced; no model, business target or load is invoked.
"""
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest
from redis.asyncio import Redis

from src.core.config import DeepAgentsConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_release_archive import archive_release, restore_release, verify_release
from tests.test_execution_worker_cli import child_environment, configure_live_rustfs, isolated_runtime


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires real isolated PostgreSQL/MySQL, RustFS configuration and explicit test Redis")
ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(scope="module")
def committed_sdk_release(tmp_path_factory):
    directory = tmp_path_factory.mktemp("sdk-main-committed-release")
    revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
        capture_output=True, check=True, text=True).stdout.strip()
    store, source = directory / "store", directory / "restored"
    reference = archive_release(ROOT, store, revision=revision)
    manifest = restore_release(store, reference, source)
    assert verify_release(store, reference) == manifest
    assert reference.source_revision == revision
    for name, material in manifest.files.items():
        content = (source / name).read_bytes()
        assert len(content) == material.size_bytes and hashlib.sha256(content).hexdigest() == material.sha256
    (directory / "release-reference.json").write_text(reference.model_dump_json(), encoding="utf-8")
    return store, source, reference


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["default", "load", "history", "both"])
@pytest.mark.parametrize("mode", ["lifespan", "cli_configuration", "cli_release"])
async def test_restored_main_and_cli_keep_sdk_execution_and_history_independent(tmp_path, committed_sdk_release, profile, mode):
    release_store, source, reference = committed_sdk_release
    load, history = profile in {"load", "both"}, profile in {"history", "both"}
    async with isolated_runtime(tmp_path) as (settings, processes, queue, objects, owned):
        configure_live_rustfs(settings)
        reference_path = tmp_path / "configured-release.json"
        reference_path.write_text(reference.model_dump_json(), encoding="utf-8")
        settings.deep_agents = DeepAgentsConfig(**{**settings.deep_agents.model_dump(),
            "enabled": load, "checkpoint_enabled": load, "governed_tools_enabled": load,
            "controlled_case_execution_enabled": load, "new_turns_enabled": False,
            "message_submission_policy": None, "controlled_case_submission_policy": None,
            "release_store": release_store, "release_reference": reference_path,
            "ai_stream_load_enabled": load, "ai_stream_history_enabled": history})
        stream = settings.orchestration.agent_task_stream + ":sdk-v2"
        settings.orchestration.agent_task_v2_stream = stream
        settings.orchestration.agent_task_v2_consumer_group = stream + ":workers"
        processes.env = child_environment(settings)
        redis = Redis.from_url(settings.database.redis_url)
        try:
            name = "sdk-restored-" + mode + "-" + profile
            child = processes.start(name, "-I", "-B",
                str(Path(__file__).with_name("ai_stream_main_composition_ports.py")), str(source), mode, profile)
            assert await processes.wait(child, timeout=180) == 0, "See preserved real child stdout/stderr"
            stdout = (tmp_path / (name + ".stdout")).read_text(encoding="utf-8")
            results = [json.loads(line) for line in stdout.splitlines() if line.startswith('{"probe": "sdk_restored_main"')]
            assert len(results) == 1
            result = results[0]
            assert result["release_reference"] == reference.model_dump(mode="json")
            assert result["mode"] == mode and result["profile"] == profile
            assert result["sdk_execution_available"] is load and result["history_enabled"] is history
            assert result["all_src_imports_inside_restored_release"] and result["shared_original_ports"]
            assert result["src_module_count"] > 1 and result["new_admission_enabled"] is False
            assert await redis.xlen(stream) == 0 and await redis.xlen(stream + ":dead_letter") == 0
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                for table in (settings.database.postgres_tool_job_table, settings.database.postgres_agent_task_table):
                    cur.execute(f"SELECT count(*) AS total FROM {table}")
                    assert cur.fetchone()["total"] == 0
            assert owned == [], "Startup must not upload business artifacts or invoke a target"
            (tmp_path / "sdk-main-composition.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
        finally:
            # This fixture's UUID stream only; never clear a shared task queue.
            await redis.delete(stream, stream + ":dead_letter")
            await redis.aclose()
