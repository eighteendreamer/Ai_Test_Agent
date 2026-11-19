"""Recorded scene navigation and frozen historical planning contracts."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.schemas.case_planning import PlanningQuery
from src.schemas.case_planning_scenes import ScenePlanningQuery, scene_decision_types
from src.schemas.case_planning_task import PlanningTaskSeed, PlanningTaskCheckpoint
from src.application.test_cases.planning_workflow import CasePlanningWorkflow
from src.application.test_cases.planning_evidence_references import evidence_reference_catalog, bind_evidence_references
from src.schemas.case_planning import PlanningEvidence
from src.schemas.case_planning_scenes import SceneReferencedEvidenceDecision, SceneEvidencePlanningDecision

ROOT = Path(__file__).resolve().parents[2]/"docs/upgrade_2026-10-03"


def actual_read_query():
    nav = json.loads((ROOT/"p5-scene-query-before/scene-query-before.json").read_bytes())["actual_pg_catalog"]["items"][0]
    return {"kind":"scene", "source_id":nav["scene_id"], "version_id":nav["version_id"], "content_hash":nav["content_hash"]}


@pytest.mark.parametrize("omitted", ["source_id","version_id","content_hash"])
def test_recorded_navigation_needs_all_fixed_scene_identity_fields(omitted):
    value = actual_read_query(); value.pop(omitted)
    with pytest.raises(ValueError, match="场景正文读取需要"):
        ScenePlanningQuery.model_validate(value)


@pytest.mark.parametrize("item_operations,references", [(False,False),(False,True),(True,False),(True,True)])
def test_scene_query_wire_is_available_in_each_supported_stage(item_operations,references):
    logic, effects = scene_decision_types(item_operations,references)
    for model in (logic,effects):
        decision = model.model_validate({"action":"query","summary":"实际场景导航","queries":[actual_read_query()]})
        assert decision.queries[0].version_id == actual_read_query()["version_id"]
    with pytest.raises(ValueError): PlanningQuery.model_validate(actual_read_query())


@pytest.mark.parametrize("folder", ["basis-ack","read-ack","basis-ack-refs","read-ack-refs"])
@pytest.mark.asyncio
async def test_actual_v12_seed_checkpoint_and_prompts_are_unchanged(folder, monkeypatch):
    raw = json.loads((ROOT/"p5-scene-planning-reference-complete"/folder/"scene-planning-recovered-pg.json").read_bytes())
    seed = PlanningTaskSeed.model_validate(raw["seed"])
    assert seed.model_dump(mode="json") == raw["seed"]
    checkpoint = PlanningTaskCheckpoint.model_validate(raw["checkpoint"])
    assert checkpoint.model_dump(mode="json") == raw["checkpoint"]
    p = seed.plan.config_snapshot.policy
    assert seed.stage_prompts.model_dump(mode="json") == raw["seed"]["stage_prompts"]
    assert seed.system_prompt == seed.stage_prompts.logic
    assert p.planning_stage_protocol == seed.stage_prompts.protocol
    assert "scene_query_protocol" not in seed.model_dump(mode="json")["plan"]["config_snapshot"]["policy"]
    # Like test_old_scene_unaware_seeds_and_prompts_remain_exact: recovery
    # consumes the frozen seed, never today's prompt builder. Exercise the
    # original workflow with no planner/model and compare the full checkpoint.
    def forbidden(*args, **kwargs):
        raise AssertionError("Historical scene recovery must not rebuild its prompt")
    monkeypatch.setattr("src.application.test_cases.planning_stages.build_stage_prompts", forbidden)
    resumed = await CasePlanningWorkflow(None).run(seed, checkpoint,
        deadline_at=datetime.now(timezone.utc) + timedelta(minutes=1))
    assert resumed.model_dump(mode="json") == raw["checkpoint"]
    assert seed.model_dump(mode="json") == raw["seed"]


def test_reference_query_keeps_the_recorded_scene_identity_until_query_consumption():
    raw = json.loads((ROOT/"p5-scene-planning-reference-complete/basis-ack-refs/scene-planning-recovered-pg.json").read_bytes())
    evidence = [PlanningEvidence.model_validate(e) for e in raw["checkpoint"]["plan"]["evidence"]]
    catalog = evidence_reference_catalog(evidence)
    wire = SceneReferencedEvidenceDecision.model_validate({"action":"query","summary":"补读实际场景", "queries":[actual_read_query()]})
    result = bind_evidence_references(wire,catalog,evidence,query_decision_type=SceneEvidencePlanningDecision)
    assert result.queries[0].model_dump(mode="json") == wire.queries[0].model_dump(mode="json")
