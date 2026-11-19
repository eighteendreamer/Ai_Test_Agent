"""Original scoped policy writes preserve every existing configuration row."""
from __future__ import annotations

import json
import os
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from src.api.routes.case_plans import router
from src.application.test_cases.planning_service import CasePlanningService, PLANNING_CONFIG_KEY
from src.infrastructure.sqlalchemy_runtime import mysql_raw_connection
from src.schemas.case_planning import CasePlanningPolicy
from src.schemas.project import ProjectCreateRequest
from tests.test_case_planning import environment, SequenceModel
from tests.test_mysql_application_schema_lifecycle import application_login, model_login, live
from tests.test_preinitialized_full_runtime import assert_mysql_runtime_originals, mysql_relation_facts

pytestmark = live


def observe(settings):
    table = settings.database.application_config_table
    with mysql_raw_connection(settings) as connection, connection.cursor() as cursor:
        return {table: mysql_relation_facts(cursor, settings, table)}


def expected_policy(scope):
    return {"scope_key": scope, "config_key": PLANNING_CONFIG_KEY, "revision": 1,
        "payload": CasePlanningPolicy(action_binding_protocol="case-action-binding-v1").model_dump(mode="json")}


def compare(p, before, after, expected):
    assert_mysql_runtime_originals(before, after, "model-not-in-this-observation",
        application_table=p.settings.database.application_config_table, application_insert=expected)


def test_original_dml_policy_insert_retains_all_prior_configuration_records(application_login, tmp_path):
    p = application_login
    expected = expected_policy(str(uuid4()))
    before = observe(p.admin)
    saved = p.configs.save(expected["config_key"], expected["payload"], scope_key=expected["scope_key"])
    assert saved.revision == expected["revision"] and saved.payload == expected["payload"]
    after = observe(p.admin)
    (tmp_path / "application-policy-observations.json").write_text(
        json.dumps({"before": before, "after": after}, indent=2), encoding="utf-8")
    compare(p, before, after, expected)
    assert all("payload_json" not in row for row in after[p.settings.database.application_config_table]["scoped_rows"])


@pytest.mark.parametrize("damage", ["missing", "original_changed", "original_deleted", "wrong_scope",
    "extra_key", "payload", "revision"])
def test_scoped_insert_never_hides_other_config_changes(application_login, damage):
    p = application_login
    expected = expected_policy(str(uuid4()))
    before = observe(p.admin)
    if damage != "missing":
        scope = str(uuid4()) if damage == "wrong_scope" else expected["scope_key"]
        p.configs.save(expected["config_key"], expected["payload"], scope_key=scope)
    if damage == "original_changed":
        p.configs.save("target.fixture", {"unexpected": True}, scope_key=p.scopes[0])
    elif damage == "original_deleted":
        with mysql_raw_connection(p.settings) as connection, connection.cursor() as cursor:
            cursor.execute("DELETE FROM original_configs WHERE scope_key=%s AND config_key=%s",
                (p.scopes[0], "target.fixture"))
            connection.commit()
    elif damage == "extra_key":
        p.configs.save("unexpected.extra", {"unexpected": True}, scope_key=expected["scope_key"])
    elif damage == "payload":
        with mysql_raw_connection(p.settings) as connection, connection.cursor() as cursor:
            cursor.execute("UPDATE original_configs SET payload_json=%s WHERE scope_key=%s AND config_key=%s",
                ('{"unexpected":true}', expected["scope_key"], expected["config_key"]))
            connection.commit()
    elif damage == "revision":
        p.configs.save(expected["config_key"], expected["payload"], scope_key=expected["scope_key"])
    with pytest.raises(AssertionError):
        compare(p, before, observe(p.admin), expected)


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv("RUN_LIVE_CASE_PLANNING_TESTS") != "1",
    reason="requires original live project/plan stores and HTTP policy route with real DML config login")
async def test_original_policy_http_route_adds_exactly_one_scoped_record(application_login, tmp_path):
    p = application_login
    async with environment(tmp_path, live=True) as env:
        models = SequenceModel()
        service = CasePlanningService(store=env.store, config_store=p.configs, project_service=env.projects,
            sources=env.sources, model_runtime_service=models)
        await service.initialize()
        project = await env.projects.create(ProjectCreateRequest(project_key="scoped-runtime", name="Scoped runtime"))
        other = await env.projects.create(ProjectCreateRequest(project_key="other-runtime", name="Other runtime"))
        expected = expected_policy(project.id)
        before = observe(p.admin)
        app = FastAPI()
        app.state.case_planning_service = service
        app.include_router(router, prefix="/api/v1")
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test/api/v1") as client:
            response = await client.put(f"/projects/{project.id}/case-plans/policy",
                json={"action_binding_protocol": "case-action-binding-v1"})
            assert response.status_code == 200, response.text
            result = response.json()
            assert result == {"scope_key": project.id, "revision": 1, "policy": expected["payload"]}
            default = await client.get(f"/projects/{other.id}/case-plans/policy")
            assert default.status_code == 200 and default.json()["scope_key"] == "global"
        after = observe(p.admin)
        (tmp_path / "http-policy-observations.json").write_text(
            json.dumps({"before": before, "after": after, "policy_response": result}, indent=2), encoding="utf-8")
        compare(p, before, after, expected)
        assert models.requests == []
