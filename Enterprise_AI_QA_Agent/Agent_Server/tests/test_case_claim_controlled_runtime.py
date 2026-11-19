"""The domain claim consumes the original controlled-case reservation."""
from copy import deepcopy
import json

import pytest

from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.application.test_cases.planning_service import CasePlanningService
from src.runtime.postgres_case_action_admission import PostgresCaseActionAdmission
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain
from tests.test_controlled_case_executor import execution, executor
from tests.test_controlled_case_graph import business_bridge
from tests.test_controlled_case_runtime import assembly, prepare
from tests.test_framework_chat_models import _config, _provider, _tool_reply
from tests.test_live_postgres_concurrency import _drop_tables


@pytest.fixture(autouse=True)
def frozen_policy(prepare_domain, monkeypatch):
    # The existing formal fixture's configuration/planner are controlled
    # sources. Freeze these flags before its real plan/run/admission exists.
    original = CasePlanningService.get_policy
    async def configured(self, project_id):
        config = await original(self, project_id)
        return config.model_copy(update={"policy": config.policy.model_copy(update={
            "action_binding_protocol": "case-action-binding-v1",
            "action_admission_protocol": "case-action-admission-v1"})})
    monkeypatch.setattr(CasePlanningService, "get_policy", configured)


@pytest.mark.asyncio
async def test_official_controlled_graph_claim_uses_original_reservation_without_legacy_checkpoint(formal_case, tmp_path):
    s = formal_case
    reply = _tool_reply("openai_chat_completions")
    reply["choices"][0]["message"]["tool_calls"][0]["function"]["arguments"] = json.dumps({
        "path": "main.py", "_case_action": {"item_key": s.item.plan_item_key}})
    with _provider("openai_chat_completions", first_reply=reply) as (url, requests):
        async def prepared(models):
            return await prepare(s, assembly(s, tmp_path/"assembly", models))
        async with execution(s, _config("openai_chat_completions", url), prepare_input=prepared) as h:
            assert s.asset.context.action_admission_protocol == "case-action-admission-v1"
            original_asset = deepcopy(s.asset.model_dump(mode="json"))
            effects = []
            async with business_bridge(h, effects, approval_required=False) as bridge:
                admission = PostgresCaseActionAdmission(runs=s.d.runs, jobs=bridge.jobs._store)
                bridge.jobs._case_action_admission = admission
                try:
                    await admission.initialize()
                    result = await ControlledCaseRuntime(runtime_service=bridge.runtime).execute(
                        h.task, executor=executor(s,h), resource_id="domain-claim-controlled", fencing_token=1)
                    job, = await bridge.jobs.list_jobs(session_id=s.session.id)
                    assert job.status.value == "completed" and len(effects) == 1 and len(requests) == 2
                    assert job.metadata["case_action_admission"]["decision"] == "no_fixed_environment"
                    assert "case_environment_check" not in job.metadata
                    assert result.graph_outcome.native_terminal is not None
                    assert s.asset.model_dump(mode="json") == original_asset
                    attempt = await s.d.runs.get_latest_attempt(s.item.id)
                    assert attempt.checkpoint_key == "controlled_case_admission"
                    assert (await s.d.runs.get_run(s.item.run_id)).results == []
                finally:
                    _drop_tables(s.h.settings, [admission.consumption.table,
                        bridge.jobs._store.effect_evidence.table, admission.operations.table])
