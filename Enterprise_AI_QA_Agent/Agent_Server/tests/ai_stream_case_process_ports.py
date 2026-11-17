"""Private test entry: original approval Worker in a fresh interpreter."""
import json
import os
from contextlib import asynccontextmanager
from copy import deepcopy
from pathlib import Path
import sys


@asynccontextmanager
async def ai_business_port(h, original, model_key):
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.application.models.framework_model_evidence import FrameworkModelEvidence
    from tests.test_ai_stream_load_tool import KEY, tool_scope

    objects = ArtifactStorageService(h.settings)
    h.policy._evidence = FrameworkModelEvidence(objects=objects, writes=h.calls)
    h.models.set_framework_model_call_policy(h.policy)
    try:
        async with tool_scope(h, runtime_port=True, model_key=model_key, table_names=(
                h.settings.database.postgres_tool_job_table, h.settings.database.postgres_tool_artifact_table)):
            descriptor, = original.runtime_preparation.initial_state["context_bundle"]["framework_tool_descriptors"]
            assert descriptor["key"] == KEY
            h.tool_registry.get(KEY).input_schema = deepcopy(descriptor["input_schema"])
            if os.environ.get("QA_AI_KILL_AFTER_LOAD_RETURN") == "1":
                import asyncio
                from redis.asyncio import Redis

                handle = h.runner.handle_ai_stream_load
                async def returned_before_observation(*args, **kwargs):
                    result = await handle(*args, **kwargs)
                    assert result["status"] == "completed"
                    assert result["metrics"]["ai_stream"]["sample_count"] == 3
                    async with Redis.from_url(h.settings.database.redis_url, decode_responses=True) as signal:
                        await signal.rpush(os.environ["QA_AI_WORKER_GATE"], "finish")
                    # The genuine handler result has not crossed ToolRuntime's
                    # returned-output journal. Only hard process death ends it.
                    await asyncio.Event().wait()
                    return result
                h.runner.handle_ai_stream_load = returned_before_observation
            # Same original approval/ToolJob ports; no extra business loop.
            from types import SimpleNamespace
            yield SimpleNamespace(runtime=h.runtime, projection=h.projector)
    finally:
        # Parent owns the original evidence objects and all borrowed tables.
        await objects.close()


if __name__ == "__main__":
    # pytest normally provides this path for historical top-level fixture
    # imports. A fresh interpreter needs the same test-only import root.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from tests.framework_worker_diagnostics import framework_worker_diagnostics

    with framework_worker_diagnostics():
        from src.core.config import Settings
        from tests.controlled_case_approval_process_ports import approval_worker
        from tests.test_ai_stream_controlled_case import ai_load_caps

        approval_worker(Settings().model_dump(mode="json"),
            json.loads(os.environ["QA_AI_WORKER_MODEL"]), os.environ["QA_AI_WORKER_PREFIX"],
            json.loads(os.environ["QA_AI_WORKER_DELIVERY"]), os.environ["QA_AI_WORKER_GATE"],
            os.environ["QA_AI_WORKER_MODE"], business_port=ai_business_port,
            settlement_recovery=os.environ.get("QA_AI_RECOVERY_PROBE") == "1", capabilities_factory=ai_load_caps)
