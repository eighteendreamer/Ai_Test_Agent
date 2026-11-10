"""HTTP serialization contract only; the execution service is a receipt stub."""
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes.run_management import router
from src.schemas.agent_task import AgentTaskAccepted, AgentTaskExecution
from src.schemas.run_management import RunItemApprovalPending
from src.schemas.session import ChatMessage, SessionDetail


def accepted_receipt(decision):
    now = datetime(2026, 11, 11, tzinfo=timezone.utc)
    task = AgentTaskExecution(id="decision-task", operation="case_approval", session_id="case-session",
        turn_id="original-turn", project_id="project-1", run_id="run-1", run_item_id="item-1",
        request_id="original-request", trace_id="original-trace", status="queued",
        reference_id="approval-1", parent_task_id="original-task", created_at=now, updated_at=now,
        lease_token="private-fixture-value", input={"worker_only": "private-fixture-value"})
    session = SessionDetail(id=task.session_id, title="Formal decision", status="waiting_approval",
        session_mode="normal", runtime_mode="background", project_id=task.project_id,
        created_at=now, updated_at=now, framework_approval_progress=[dict(
            approval_id="approval-1", turn_id=task.turn_id, tool_key="inspect", tool_name="Inspect",
            decision=decision, phase="decision_submitted", observed_at=now,
            delivery_state="queued", tool_status="waiting_approval", task_status="queued")])
    return AgentTaskAccepted(task=task, session=session,
        output=ChatMessage(id="receipt_decision-task", role="system", content="Decision queued",
            created_at=now, metadata={"persist_transcript": False, "context_eligible": False}))


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_formal_decision_receipt_returns_202_without_worker_authority(decision):
    receipt = accepted_receipt(decision)
    calls = []
    async def resolve_item_approval(item_id, payload):
        calls.append((item_id, payload.model_dump(mode="json")))
        return receipt
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.test_run_execution_service = SimpleNamespace(resolve_item_approval=resolve_item_approval)
    payload = dict(approval_id="approval-1", decision=decision, reason="Fixture human decision")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://contract") as client:
        response = await client.post("/api/v1/run-items/item-1/approval", json=payload)
    assert response.status_code == 202, response.text
    assert response.json() == receipt.model_dump(mode="json")
    assert "lease_token" not in response.json()["task"] and "input" not in response.json()["task"]
    assert "private-fixture-value" not in response.text
    assert response.json()["session"]["framework_approval_progress"][0]["phase"] == "decision_submitted"
    assert response.json()["task"]["status"] == "queued" and receipt.task.attempt_no == 0
    assert calls == [("item-1", {**payload, "client_request_id": None})]


@pytest.mark.asyncio
async def test_legacy_pending_receipt_retains_200_and_its_original_fields():
    pending = RunItemApprovalPending(session_id="session-1", run_id="run-1", run_item_id="item-1",
        attempt_no=1, approval_id="approval-2", tool_job_id="job-2", summary="Next operation needs approval")
    async def resolve_item_approval(item_id, payload):
        return pending
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.test_run_execution_service = SimpleNamespace(resolve_item_approval=resolve_item_approval)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://contract") as client:
        response = await client.post("/api/v1/run-items/item-1/approval",
            json=dict(approval_id="approval-1", decision="approved"))
    assert response.status_code == 200 and response.json() == pending.model_dump(mode="json")


def test_formal_accepted_response_is_declared_separately_from_legacy_200():
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    responses = app.openapi()["paths"]["/api/v1/run-items/{item_id}/approval"]["post"]["responses"]
    assert responses["202"]["content"]["application/json"]["schema"] == {"$ref": "#/components/schemas/AgentTaskAccepted"}
    alternatives = responses["200"]["content"]["application/json"]["schema"]["anyOf"]
    assert {entry["$ref"].rsplit("/", 1)[1] for entry in alternatives} == {
        "AgentTaskAccepted", "RunItemApprovalPending", "TestCaseResultRecord"}
