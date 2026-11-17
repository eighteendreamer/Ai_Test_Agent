"""Only selected by the isolated archived execution entry, never default pytest."""
from copy import deepcopy
import hashlib
import inspect
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest

from src.application.performance.perf_metrics_store import PerfMetricsStore
from src.application.performance.perf_runner_service import PerfRunnerService
from src.application.report_service import ReportService
from src.core.config import DeepAgentsConfig
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.storage_utils import make_json_safe
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from tests.test_agent_task_dispatch import harness
from tests.test_ai_stream_frozen_case import reviewed_domain, formal_harness
from tests.test_ai_stream_controlled_case import (
    test_reviewed_load_uses_dual_owner_approval_and_original_case_settlement as run_formal,
)


@pytest.mark.asyncio
async def test_archived_formal_sdk(formal_harness, tmp_path):
    source = Path(os.environ["QA_ARCHIVED_SOURCE"]).resolve()
    store = Path(os.environ["QA_ARCHIVED_STORE"])
    reference_path = Path(os.environ["QA_ARCHIVED_REFERENCE"])
    reference = json.loads(reference_path.read_text(encoding="utf-8"))
    evidence = Path(os.environ["QA_ARCHIVED_EVIDENCE"])
    transport, decision = os.environ["QA_ARCHIVED_TRANSPORT"], os.environ["QA_ARCHIVED_DECISION"]
    caps = FrameworkWorkerCapabilities.from_release(store, reference, deepagents_available=True)
    installed = []

    async def before(p):
        assert p.s.binding.release_reference.model_dump(mode="json") == reference
        assert len(p.sends) == 1
        p.h.settings.deep_agents = DeepAgentsConfig(**{**p.h.settings.deep_agents.model_dump(),
            "enabled": True, "checkpoint_enabled": True, "governed_tools_enabled": True,
            "controlled_case_execution_enabled": True, "ai_stream_load_enabled": True,
            "ai_stream_history_enabled": False, "new_turns_enabled": False,
            "message_submission_policy": None, "controlled_case_submission_policy": None,
            "release_store": store, "release_reference": reference_path})
        configured = FrameworkWorkerCapabilities.from_configuration(p.h.settings.deep_agents)
        assert configured.ai_stream_load_available and configured.release_reference == p.s.binding.release_reference
        runner = PerfRunnerService.from_ai_stream_configuration(p.h.settings,
            model_runtime_service=p.h.models, tool_job_service=p.h.jobs,
            artifact_storage_service=p.h.policy._evidence._objects, framework_capabilities=configured)
        assert runner._models is p.h.models and runner._jobs is p.h.jobs
        assert runner._objects is p.h.policy._evidence._objects
        assert Path(inspect.getfile(type(runner))).resolve().is_relative_to(source)
        assert Path(runner.handle_ai_stream_load.__code__.co_filename).resolve().is_relative_to(source)
        assert p.h.tools._handlers["performance-test-runner"].__name__ == "_run_performance_test_runner"
        # The existing formal fixture owns the single-approval runtime ports;
        # replace only its explicit SDK port using the real configuration factory.
        p.h.runner = p.h.tools._ai_stream_load_runner = runner
        installed.append({"same_original_ports": True, "factory_configured": True,
            "source_revision": configured.release_reference.source_revision,
            "binding_release": p.s.binding.release_reference.model_dump(mode="json")})

    async def after(p):
        original = deepcopy(p.job)
        settings = p.h.settings.model_copy(deep=True)
        settings.database.postgres_perf_runs_table = "ai_archive_index_" + uuid4().hex
        settings.deep_agents.ai_stream_history_enabled = True
        settings.deep_agents.ai_stream_load_enabled = False
        settings.deep_agents.controlled_case_execution_enabled = False
        settings.deep_agents.enabled = settings.deep_agents.checkpoint_enabled = False
        configured = FrameworkWorkerCapabilities.from_configuration(settings.deep_agents)
        assert configured.ai_stream_load_available is configured.deepagents_available is False
        reader = ReportService.from_configuration(settings, store=p.h.store, tool_job_service=p.h.jobs,
            artifact_storage_service=p.h.policy._evidence._objects, framework_capabilities=configured)
        metrics = PerfMetricsStore(settings)
        try:
            assert await metrics.initialize()
            assert await metrics.list_ai_stream_reports(project_id=p.formal.project.id) == []
            receipts = [await reader.index_ai_stream_history(original.session_id, original.id) for _ in range(2)]
            assert all(r.status == "saved" and not r.retryable and r.tool_job_id == original.id for r in receipts)
            rows = await metrics.list_ai_stream_reports(project_id=p.formal.project.id)
            assert len(rows) == 1 and rows[0]["run_id"] == original.id
            assert rows[0]["metrics"] == original.output_payload["metrics"]
            assert rows[0]["source"]["measurement_sha256"] == hashlib.sha256(p.measurement).hexdigest()
            assert await p.h.jobs.get_job(original.id) == original
            assert await p.s.calls.snapshot(p.s.binding) == p.ledger and len(p.sends) == 5
            assert original.output_payload["metrics_persistence"]["status"] == "not_configured"
            (evidence / "archived-history-index.json").write_text(json.dumps(make_json_safe({"receipts": [r.model_dump(mode="json") for r in receipts],
                "history": rows, "original_metrics_persistence": original.output_payload["metrics_persistence"],
                "measurement_sha256": hashlib.sha256(p.measurement).hexdigest(), "provider_calls": len(p.sends),
                "execution_disabled_while_indexing": True}), indent=2), encoding="utf-8")
        finally:
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(f"DROP TABLE IF EXISTS {metrics._table}")

    await run_formal(formal_harness, tmp_path, transport, decision,
        release_capabilities=caps, before_approval_claim=before, after_approved=after if decision == "approved" else None)
    assert len(installed) == 1
    # Copy only the fixture's explicit export inventory, never arbitrary files.
    names = ["formal-load-counts.json", "formal-load-outcome.json"]
    if decision == "approved": names.append("formal-load-original.json")
    for name in names:
        (evidence / name).write_bytes((tmp_path / name).read_bytes())
    (evidence / "archived-factory.json").write_text(json.dumps(installed[0], indent=2), encoding="utf-8")
