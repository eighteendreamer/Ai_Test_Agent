"""Preserve the defer reason lost by the real §522 independent Worker sample."""
import json
import logging

import pytest

from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher
from src.core.log_format import ContextFormatter
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.framework_release import FrameworkReleaseReference
from tests.test_agent_v2_worker_contract import _Settings, _Tasks, binding, command, stored_task


# Exact public artifact identities from f-522-approval-final. The captured
# agent_case_execution_deferred diagnostics had error_type and automatic_replay,
# but lost defer_reason. Correlation IDs and private task payloads are omitted.
OLD = FrameworkReleaseReference(
    archive_sha256="d4b214a5a3ec3e20d7c84af1d0ab5a0d94d8b8f900c58c614c14e77b16b58025",
    size_bytes=3519358, source_revision="26b1208a7c0a5a14b8686458d1b250cdf7e67990")
NEW = FrameworkReleaseReference(
    archive_sha256="c30c6d94825b6a052a7040ed92aaaa4ad9e42337af314ff538a718b363473870",
    size_bytes=3519724, source_revision="250a2b2cdd7b8103d524cf0f8cf6be6b32d6ed28")


@pytest.mark.asyncio
async def test_real_release_mismatch_retains_reason_in_production_formatter(caplog):
    runtime_binding = binding(release_reference=OLD)
    stored = stored_task(runtime_binding)
    stored.operation, stored.status = "case_approval", "queued"
    tasks = _Tasks(stored)
    capabilities = FrameworkWorkerCapabilities("a" * 64, True, release_reference=NEW)
    dispatcher = AgentTaskDispatcher(_Settings(), tasks, None, None,
        controlled_case_runtime=object(), framework_capabilities=capabilities)
    delivery = command(runtime_binding).model_copy(update={"operation": "case_approval"})
    with caplog.at_level(logging.WARNING, logger="src.application.orchestration.agent_task_dispatcher"):
        with pytest.raises(TaskDeferred, match="^framework_release_artifact_unavailable$"):
            await dispatcher._handle_controlled_case(delivery, stored, capabilities, "different-release", "test-stream")
    assert tasks.claimed == []
    record, = [r for r in caplog.records if r.message == "agent_case_execution_deferred"]
    assert record.defer_reason == "framework_release_artifact_unavailable"
    diagnostics = json.loads(ContextFormatter("%(message)s").format(record).split(" diagnostics=", 1)[1])
    assert diagnostics == {"task_id": stored.id, "error_type": "TaskDeferred",
        "defer_reason": "framework_release_artifact_unavailable", "automatic_replay": False}


@pytest.mark.parametrize("value,expected", [
    ("framework_release_artifact_unavailable", "framework_release_artifact_unavailable"),
    (None, None), ({"private": "not a scalar"}, "<unsupported>"),
])
def test_defer_diagnostics_keep_existing_scalar_and_private_extra_rules(value, expected):
    record = logging.makeLogRecord({"msg": "controlled_case_approval_source_rejected",
        "levelno": logging.WARNING, "levelname": "WARNING", "defer_reason": value,
        "private_payload": "private prompt must remain absent"})
    rendered = ContextFormatter("%(message)s").format(record)
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {"defer_reason": expected}
    assert "private prompt" not in rendered and "not a scalar" not in rendered
