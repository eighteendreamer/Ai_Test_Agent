from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes.run_management import router as run_router
from src.application.runtime.tool_job_service import ToolJobService
from src.application.test_runs.run_service import TestRunService as _RunService
from src.application.test_runs.run_store import InMemoryTestRunStore
from src.domain.models import SessionRecord
from src.runtime.store import InMemorySessionStore
from src.runtime.tool_job_store import InMemoryToolJobStore
from src.schemas.case_management import (
    TestCaseAssertion as _CaseAssertion,
    TestCaseRecord as _CaseRecord,
    TestCaseSourceRef as _CaseSourceRef,
    TestCaseStep as _CaseStep,
    TestCaseVersionRecord as _CaseVersionRecord,
)
from src.schemas.project import ProjectRecord
from src.schemas.run_management import (
    RegressionRunCreateRequest,
    RunClaimRequest,
    RunItemCompleteRequest,
    RunItemCompletion,
    RunItemLeaseRequest,
    TestCaseResultRecord as _CaseResultRecord,
    TestRunCreateRequest as _RunCreateRequest,
    TestRunItemRecord as _RunItemRecord,
    TestRunRecord as _RunRecord,
    TestRunStats as _RunStats,
)
from src.schemas.suite_management import (
    TestSuiteItemRecord as _SuiteItemRecord,
    TestSuiteRecord as _SuiteRecord,
)
from src.schemas.session import (
    RuntimeMode,
    SessionMode,
    SessionStatus,
    ToolApprovalRequest,
    ToolApprovalStatus,
)
from src.schemas.tool_job import ToolJobRecord as _ToolJobRecord
from src.schemas.tool_job import ToolJobStatus


class _Projects:
    def __init__(self, project):
        self.project = project

    async def require_active(self, project_id):
        assert project_id == self.project.id
        return self.project

    async def get(self, project_id):
        assert project_id == self.project.id
        return self.project


class _Suites:
    def __init__(self, suite):
        self.suite = suite

    async def get(self, suite_id):
        assert suite_id == self.suite.suite.id
        return self.suite


class _Cases:
    def __init__(self, cases, versions):
        self.cases = cases
        self.versions = versions

    async def get_cases(self, ids):
        return {item: self.cases[item] for item in ids}

    async def get_versions(self, ids):
        return {item: self.versions[item] for item in ids}

    async def get_case(self, case_id):
        return self.cases[case_id]

    async def get_version(self, version_id):
        return self.versions[version_id]


def _components(*, store=None, session_store=None, tool_job_service=None):
    now = datetime.now(timezone.utc)
    project = ProjectRecord(
        id="project-1",
        project_key="orders",
        name="Orders",
        status="active",
        created_at=now,
        updated_at=now,
    )
    cases = {}
    versions = {}
    suite_items = []
    for index in range(2):
        case_id = f"case-{index}"
        version_id = f"version-{index}"
        case = _CaseRecord(
            id=case_id,
            project_id=project.id,
            case_key=f"case_{index}",
            title=f"订单用例 {index}",
            mode_key="api_testing",
            case_type="api",
            lifecycle_status="active",
            active_version_id=version_id,
            created_at=now,
            updated_at=now,
        )
        version = _CaseVersionRecord(
            id=version_id,
            case_id=case_id,
            version=1,
            steps=[_CaseStep(order=1, action=f"GET /orders/{index}")],
            assertions=[_CaseAssertion(kind="status_code", expected=200)],
            source_refs=[_CaseSourceRef(source_type="api_doc", source_id="doc-1")],
            model_key="model-1",
            prompt_version="prompt-1",
            skill_versions={"generate-test-cases": "v1"},
            content_hash=(str(index) * 64)[:64],
            created_at=now,
        )
        cases[case_id] = case
        versions[version_id] = version
        versions[f"{version_id}-v2"] = version.model_copy(
            update={
                "id": f"{version_id}-v2",
                "version": 2,
                "content_hash": (chr(97 + index) * 64),
            }
        )
        suite_items.append(
            _SuiteItemRecord(
                id=f"suite-item-{index}",
                suite_id="suite-1",
                case_id=case_id,
                case_version_id=version_id,
                position=index + 1,
                created_at=now,
            )
        )
    suite = SimpleNamespace(
        suite=_SuiteRecord(
            id="suite-1",
            project_id=project.id,
            name="Orders suite",
            status="active",
            created_at=now,
            updated_at=now,
        ),
        items=suite_items,
    )
    service = _RunService(
        store=store or InMemoryTestRunStore(),
        project_service=_Projects(project),
        suite_service=_Suites(suite),
        test_case_service=_Cases(cases, versions),
        session_store=session_store,
        tool_job_service=tool_job_service,
    )
    return service, cases, versions


class _NoDetailRegressionStore(InMemoryTestRunStore):
    def __init__(self):
        super().__init__()
        self.reject_detail_reads = False

    async def get_run(self, run_id):
        if self.reject_detail_reads:
            raise AssertionError("Regression creation must not load the full parent run detail")
        return await super().get_run(run_id)


class _EventSessions:
    def __init__(self):
        self.events = []

    async def append_event(self, session_id, event):
        self.events.append((session_id, event))


class _ApprovalSessions(_EventSessions):
    def __init__(self, approval=None):
        super().__init__()
        self.approval = approval

    async def get_session(self, session_id):
        return SimpleNamespace(id=session_id, project_id="project-1")

    async def list_approvals(self, session_id):
        if self.approval is None or self.approval.session_id != session_id:
            return []
        return [self.approval]

    async def resolve_approval(self, session_id, approval_id, status, reason=None):
        if self.approval is None or self.approval.id != approval_id:
            raise KeyError(approval_id)
        if self.approval.status != ToolApprovalStatus.pending:
            if self.approval.status == status:
                return self.approval
            raise ValueError(f"Approval already resolved: {approval_id}")
        self.approval.status = status
        self.approval.decision_note = reason
        self.approval.resolved_at = datetime.now(timezone.utc)
        return self.approval


class _ApprovalJobs:
    def __init__(self):
        self.status = "waiting_approval"
        self.denied = []
        self.cancelled = []

    async def get_job(self, job_id):
        return SimpleNamespace(id=job_id, status=self.status)

    async def mark_denied(self, job_id, summary, output_payload=None):
        self.status = "denied"
        self.denied.append((job_id, summary, output_payload))
        return SimpleNamespace(id=job_id, status=self.status)

    async def cancel_job(self, job_id, reason=None):
        self.status = "cancelled"
        self.cancelled.append((job_id, reason))
        return SimpleNamespace(id=job_id, status=self.status)


def _seed_failed_parent(store, case_count, *, session_id=None):
    now = datetime.now(timezone.utc)
    parent = _RunRecord(
        id="bulk-parent-run",
        project_id="project-1",
        suite_id="suite-1",
        mode_key="api_testing",
        session_id=session_id,
        status="completed",
        stats=_RunStats(total=case_count, failed=case_count),
        created_at=now,
        updated_at=now,
        completed_at=now,
    )
    store._runs[parent.id] = parent
    store._item_ids_by_run[parent.id] = []
    store._attempt_ids_by_run[parent.id] = []
    store._result_ids_by_run[parent.id] = []
    for index in range(case_count):
        item_id = f"bulk-item-{index}"
        result_id = f"bulk-result-{index}"
        item = _RunItemRecord(
            id=item_id,
            run_id=parent.id,
            case_id=f"bulk-case-{index}",
            case_version_id=f"bulk-version-{index}",
            position=index + 1,
            status="failed",
            result_id=result_id,
            created_at=now,
            updated_at=now,
            completed_at=now,
        )
        result = _CaseResultRecord(
            id=result_id,
            run_id=parent.id,
            run_item_id=item_id,
            case_id=item.case_id,
            case_version_id=item.case_version_id,
            attempt_id=f"bulk-attempt-{index}",
            attempt_no=1,
            status="failed",
            summary="failed",
            payload_hash=f"{index:064x}"[-64:],
            created_at=now,
        )
        store._items[item_id] = item
        store._results[result_id] = result
        store._item_ids_by_run[parent.id].append(item_id)
        store._result_ids_by_run[parent.id].append(result_id)
    return parent


@pytest.mark.asyncio
async def test_regression_run_selects_failures_and_freezes_original_versions():
    service, cases, versions = _components()
    parent = await service.create_run(
        "suite-1",
        _RunCreateRequest(mode_key="api_testing"),
    )
    claims = await service.claim(
        parent.run.id,
        RunClaimRequest(worker_id="worker-1", limit=2, lease_seconds=300),
    )
    for index, claim in enumerate(claims.claims):
        await service.start_item(
            claim.item.id,
            RunItemLeaseRequest(lease_token=claim.lease_token),
        )
        await service.complete_item(
            claim.item.id,
            RunItemCompleteRequest(
                lease_token=claim.lease_token,
                status="failed" if index == 0 else "passed",
                summary="failed" if index == 0 else "passed",
            ),
        )

    regression = await service.create_regression(
        parent.run.id,
        RegressionRunCreateRequest(),
    )
    detail = await service.get(regression.run.id)
    original = await service.get(parent.run.id)

    assert regression.run.run_kind == "regression"
    assert regression.run.parent_run_id == parent.run.id
    assert len(detail.items) == 1
    assert detail.items[0].case_id == "case-0"
    assert detail.items[0].case_version_id == "version-0"
    assert detail.items[0].regression_source_result_id == original.results[0].id
    assert original.run.run_kind == "normal"
    assert original.items[0].result_id == original.results[0].id

    regression_claim = (
        await service.claim(
            regression.run.id,
            RunClaimRequest(worker_id="regression-worker", lease_seconds=300),
        )
    ).claims[0]
    await service.start_item(
        regression_claim.item.id,
        RunItemLeaseRequest(lease_token=regression_claim.lease_token),
    )
    regression_result = await service.complete_item(
        regression_claim.item.id,
        RunItemCompleteRequest(
            lease_token=regression_claim.lease_token,
            status="passed",
            summary="regression passed",
        ),
    )

    assert regression_result.regression_source_result_id == original.results[0].id


@pytest.mark.asyncio
async def test_regression_creation_does_not_load_full_parent_run_detail():
    store = _NoDetailRegressionStore()
    service, _, _ = _components(store=store)
    parent = await service.create_run(
        "suite-1",
        _RunCreateRequest(mode_key="api_testing"),
    )
    claims = await service.claim(
        parent.run.id,
        RunClaimRequest(worker_id="worker-1", limit=2, lease_seconds=300),
    )
    for index, claim in enumerate(claims.claims):
        await service.start_item(
            claim.item.id,
            RunItemLeaseRequest(lease_token=claim.lease_token),
        )
        await service.complete_item(
            claim.item.id,
            RunItemCompleteRequest(
                lease_token=claim.lease_token,
                status="failed" if index == 0 else "passed",
                summary="completed",
            ),
        )

    store.reject_detail_reads = True
    regression = await service.create_regression(
        parent.run.id,
        RegressionRunCreateRequest(),
    )

    assert len(regression.items) == 1
    assert regression.items[0].case_id == "case-0"


@pytest.mark.asyncio
@pytest.mark.parametrize("case_count", [1_000, 10_000])
async def test_default_regression_capacity_scales_with_selected_failures(case_count):
    store = _NoDetailRegressionStore()
    sessions = _EventSessions()
    service, _, _ = _components(store=store, session_store=sessions)
    parent = _seed_failed_parent(store, case_count, session_id="bulk-session")

    store.reject_detail_reads = True
    regression = await service.create_regression(
        parent.id,
        RegressionRunCreateRequest(),
    )

    assert len(regression.items) == case_count
    assert regression.items[0].regression_source_result_id == "bulk-result-0"
    assert regression.items[-1].regression_source_result_id == (
        f"bulk-result-{case_count - 1}"
    )
    assert regression.items[-1].position == case_count
    assert regression.attempts == []
    assert len(sessions.events) == 1
    event_payload = sessions.events[0][1].payload
    assert event_payload["source_result_count"] == case_count
    assert len(event_payload["source_result_ids"]) == 100
    assert event_payload["source_result_ids_truncated"] is True


@pytest.mark.asyncio
async def test_regression_rejects_passed_result_and_accepts_explicit_new_version():
    service, cases, versions = _components()
    parent = await service.create_run("suite-1", _RunCreateRequest(mode_key="api_testing"))
    claims = (
        await service.claim(
            parent.run.id,
            RunClaimRequest(worker_id="worker-1", limit=2, lease_seconds=300),
        )
    ).claims
    results = []
    for index, claim in enumerate(claims):
        await service.start_item(
            claim.item.id,
            RunItemLeaseRequest(lease_token=claim.lease_token),
        )
        results.append(
            await service.complete_item(
                claim.item.id,
                RunItemCompleteRequest(
                    lease_token=claim.lease_token,
                    status="passed" if index == 0 else "failed",
                    summary="completed",
                ),
            )
        )

    with pytest.raises(ValueError, match="not eligible"):
        await service.create_regression(
            parent.run.id,
            RegressionRunCreateRequest(result_ids=[results[0].id]),
        )

    with pytest.raises(ValueError, match="active version"):
        await service.create_regression(
            parent.run.id,
            RegressionRunCreateRequest(
                result_ids=[results[1].id],
                version_overrides={"case-1": "version-1-v2"},
            ),
        )

    cases["case-1"] = cases["case-1"].model_copy(
        update={"active_version_id": "version-1-v2"}
    )
    regression = await service.create_regression(
        parent.run.id,
        RegressionRunCreateRequest(
            result_ids=[results[1].id],
            version_overrides={"case-1": "version-1-v2"},
        ),
    )

    assert regression.items[0].case_version_id == "version-1-v2"
    assert regression.items[0].regression_source_result_id == results[1].id


@pytest.mark.asyncio
async def test_regression_reports_missing_source_run_item_before_sorting():
    store = InMemoryTestRunStore()
    service, _, _ = _components(store=store)
    parent = await service.create_run("suite-1", _RunCreateRequest(mode_key="api_testing"))
    claim = (
        await service.claim(
            parent.run.id,
            RunClaimRequest(worker_id="worker-1", limit=1, lease_seconds=300),
        )
    ).claims[0]
    await service.start_item(
        claim.item.id,
        RunItemLeaseRequest(lease_token=claim.lease_token),
    )
    await service.complete_item(
        claim.item.id,
        RunItemCompleteRequest(
            lease_token=claim.lease_token,
            status="failed",
            summary="failed",
        ),
    )
    remaining_claim = (
        await service.claim(
            parent.run.id,
            RunClaimRequest(worker_id="worker-1", limit=1, lease_seconds=300),
        )
    ).claims[0]
    await service.start_item(
        remaining_claim.item.id,
        RunItemLeaseRequest(lease_token=remaining_claim.lease_token),
    )
    await service.complete_item(
        remaining_claim.item.id,
        RunItemCompleteRequest(
            lease_token=remaining_claim.lease_token,
            status="passed",
            summary="passed",
        ),
    )
    del store._items[claim.item.id]

    with pytest.raises(KeyError, match=f"Regression source run item not found: {claim.item.id}"):
        await service.create_regression(parent.run.id, RegressionRunCreateRequest())


@pytest.mark.asyncio
async def test_regression_system_api_creates_a_new_fixed_version_run():
    service, _, _ = _components()
    app = FastAPI()
    app.include_router(run_router, prefix="/api/v1")
    app.state.test_run_service = service
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        created = await client.post(
            "/api/v1/suites/suite-1/runs",
            json={"mode_key": "api_testing"},
        )
        parent_run_id = created.json()["run"]["id"]
        claimed = await client.post(
            f"/api/v1/runs/{parent_run_id}/claim",
            json={"worker_id": "api-worker", "limit": 2, "lease_seconds": 300},
        )
        claims = claimed.json()["claims"]
        for index, claim in enumerate(claims):
            item_id = claim["item"]["id"]
            lease_token = claim["lease_token"]
            await client.post(
                f"/api/v1/run-items/{item_id}/start",
                json={"lease_token": lease_token},
            )
            await client.post(
                f"/api/v1/run-items/{item_id}/complete",
                json={
                    "lease_token": lease_token,
                    "status": "failed" if index == 0 else "passed",
                    "summary": "system api result",
                },
            )
        regression = await client.post(
            f"/api/v1/runs/{parent_run_id}/regression",
            json={},
        )

    assert regression.status_code == 201
    payload = regression.json()
    assert payload["run"]["run_kind"] == "regression"
    assert payload["run"]["parent_run_id"] == parent_run_id
    assert len(payload["items"]) == 1
    assert payload["items"][0]["case_version_id"] == "version-0"
    assert payload["items"][0]["regression_source_result_id"]


@pytest.mark.asyncio
async def test_regression_system_api_handles_one_thousand_failed_results():
    store = _NoDetailRegressionStore()
    service, _, _ = _components(store=store)
    parent = _seed_failed_parent(store, 1_000)
    store.reject_detail_reads = True
    app = FastAPI()
    app.include_router(run_router, prefix="/api/v1")
    app.state.test_run_service = service
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/api/v1/runs/{parent.id}/regression",
            json={},
        )

    assert response.status_code == 201
    payload = response.json()
    assert payload["run"]["stats"]["total"] == 1_000
    assert len(payload["items"]) == 1_000
    assert payload["items"][-1]["regression_source_result_id"] == "bulk-result-999"


@pytest.mark.asyncio
async def test_regression_center_system_api_uses_keyset_pagination():
    service, _, _ = _components()
    parent = await service.create_run(
        "suite-1",
        _RunCreateRequest(mode_key="api_testing"),
    )
    claims = (
        await service.claim(
            parent.run.id,
            RunClaimRequest(worker_id="worker-1", limit=2, lease_seconds=300),
        )
    ).claims
    for claim in claims:
        await service.start_item(
            claim.item.id,
            RunItemLeaseRequest(lease_token=claim.lease_token),
        )
        await service.complete_item(
            claim.item.id,
            RunItemCompleteRequest(
                lease_token=claim.lease_token,
                status="failed",
                summary=f"failed {claim.item.case_id}",
                evidence_refs=[
                    {
                        "evidence_type": "http_response",
                        "evidence_id": f"evidence-{claim.item.case_id}",
                    }
                ],
                artifact_ids=[f"artifact-{claim.item.case_id}"],
                verification_ids=[f"verification-{claim.item.case_id}"],
            ),
        )
    await service.create_regression(parent.run.id, RegressionRunCreateRequest())
    app = FastAPI()
    app.include_router(run_router, prefix="/api/v1")
    app.state.test_run_service = service
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.get(
            "/api/v1/projects/project-1/regression-failures",
            params={"limit": 1},
        )
        assert first.status_code == 200
        first_payload = first.json()
        second = await client.get(
            "/api/v1/projects/project-1/regression-failures",
            params={"limit": 1, "cursor": first_payload["next_cursor"]},
        )

    assert second.status_code == 200
    second_payload = second.json()
    assert first_payload["has_more"] is True
    assert first_payload["next_cursor"]
    assert len(first_payload["items"]) == 1
    assert len(second_payload["items"]) == 1
    assert first_payload["items"][0]["source_result_id"] != (
        second_payload["items"][0]["source_result_id"]
    )
    assert first_payload["items"][0]["case_title"].startswith("订单用例")
    assert first_payload["items"][0]["evidence_count"] == 1
    assert first_payload["items"][0]["artifact_count"] == 1
    assert first_payload["items"][0]["verification_count"] == 1
    assert first_payload["items"][0]["regression_batch_count"] == 1
    assert first_payload["items"][0]["latest_regression"]["item_status"] == "queued"


@pytest.mark.asyncio
async def test_regression_context_system_api_exposes_only_public_evidence_links():
    store = InMemoryTestRunStore()
    service, _, _ = _components(store=store)
    parent = await service.create_run(
        "suite-1",
        _RunCreateRequest(mode_key="api_testing"),
    )
    store._runs[parent.run.id] = parent.run.model_copy(update={"session_id": "session-1"})
    claim = (
        await service.claim(
            parent.run.id,
            RunClaimRequest(worker_id="worker-1", limit=1, lease_seconds=300),
        )
    ).claims[0]
    await service.start_item(
        claim.item.id,
        RunItemLeaseRequest(lease_token=claim.lease_token),
    )
    result = await service.complete_item(
        claim.item.id,
        RunItemCompleteRequest(
            lease_token=claim.lease_token,
            status="failed",
            summary="status assertion failed secret=fixture-only",
            actual={
                "response_path": "C:/private/results/response.json",
                "verification_results": [
                    {
                        "id": "verification-1",
                        "session_id": "session-1",
                        "turn_id": "turn-1",
                        "trace_id": "trace-1",
                        "verifier": "http_status",
                        "status": "failed",
                        "summary": "expected 200, got 500; dump C:/private/verify.json",
                        "assertion_count": 1,
                        "passed_count": 0,
                        "failed_count": 1,
                        "evidence": [],
                        "metadata": {"internal_path": "C:/private/verification.json"},
                        "created_at": datetime.now(timezone.utc).isoformat(),
                    },
                    {"id": "ambiguous", "verifier": "body", "status": "passed"},
                    {"id": "ambiguous", "verifier": "body", "status": "failed"},
                    {"id": "unlinked", "status": "passed"},
                ],
            },
            evidence_refs=[
                {
                    "evidence_type": "artifact",
                    "evidence_id": "artifact-1",
                    "label": "C:/private/results/response.json",
                    "uri": "rustfs://private-bucket/internal-key",
                    "metadata": {"local_path": "C:/private/results/response.json"},
                }
            ],
            artifact_ids=["artifact-1"],
            verification_ids=["verification-1", "ambiguous"],
            metrics={
                "duration_ms": 125,
                "nested": [{"secret": "fixture-only"}],
                "storage_uri": "rustfs://private-bucket/internal-metrics.json",
            },
            error_message="HTTP 500 file:///internal/results",
        ),
    )
    app = FastAPI()
    app.include_router(run_router, prefix="/api/v1")
    app.state.test_run_service = service
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(
            f"/api/v1/test-results/{result.id}/regression-context"
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["source_result_id"] == result.id
    assert payload["summary"] == "status assertion failed secret=[REDACTED]"
    assert payload["error_message"] == "Internal location redacted"
    assert payload["metrics"] == {"duration_ms": 125, "nested": [{"secret": "[REDACTED]"}]}
    page = await service.list_regression_failures(parent.run.project_id, failure_status=None,
        mode_key=None, cursor=None, limit=10)
    assert page.items[0].summary == payload["summary"]
    assert page.items[0].error_message == payload["error_message"]
    assert len(payload["verifications"]) == 1
    assert "fixture-only" not in response.text
    assert payload["evidence"] == [
        {
            "evidence_type": "artifact",
            "evidence_id": "artifact-1",
            "label": "artifact",
        }
    ]
    assert payload["artifacts"] == [
        {
            "artifact_id": "artifact-1",
            "content_url": "/api/v1/sessions/session-1/artifacts/artifact-1/content",
        }
    ]
    assert payload["verifications"][0]["id"] == "verification-1"
    assert payload["verifications"][0]["status"] == "failed"
    serialized = response.text
    assert "rustfs://" not in serialized
    assert "C:/private" not in serialized
    assert '"actual"' not in serialized


@pytest.mark.asyncio
async def test_regression_batches_system_api_uses_keyset_timeline():
    service, _, _ = _components()
    parent = await service.create_run(
        "suite-1",
        _RunCreateRequest(mode_key="api_testing"),
    )
    claims = (
        await service.claim(
            parent.run.id,
            RunClaimRequest(worker_id="worker-1", limit=2, lease_seconds=300),
        )
    ).claims
    source_result_id = None
    for index, claim in enumerate(claims):
        await service.start_item(
            claim.item.id,
            RunItemLeaseRequest(lease_token=claim.lease_token),
        )
        result = await service.complete_item(
            claim.item.id,
            RunItemCompleteRequest(
                lease_token=claim.lease_token,
                status="failed" if index == 0 else "passed",
                summary="failed" if index == 0 else "passed",
            ),
        )
        if index == 0:
            source_result_id = result.id
    assert source_result_id
    await service.create_regression(
        parent.run.id,
        RegressionRunCreateRequest(result_ids=[source_result_id]),
    )
    await service.create_regression(
        parent.run.id,
        RegressionRunCreateRequest(result_ids=[source_result_id]),
    )
    app = FastAPI()
    app.include_router(run_router, prefix="/api/v1")
    app.state.test_run_service = service
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = await client.get(
            f"/api/v1/test-results/{source_result_id}/regression-batches",
            params={"limit": 1},
        )
        assert first.status_code == 200
        first_payload = first.json()
        second = await client.get(
            f"/api/v1/test-results/{source_result_id}/regression-batches",
            params={"limit": 1, "cursor": first_payload["next_cursor"]},
        )

    assert second.status_code == 200
    second_payload = second.json()
    assert first_payload["source_result_id"] == source_result_id
    assert first_payload["has_more"] is True
    assert first_payload["next_cursor"]
    assert len(first_payload["items"]) == 1
    assert len(second_payload["items"]) == 1
    assert first_payload["items"][0]["run_id"] != second_payload["items"][0]["run_id"]
    assert first_payload["items"][0]["run_kind"] == "regression"
    assert first_payload["items"][0]["parent_run_id"] == parent.run.id
    assert first_payload["items"][0]["item_status"] == "queued"


@pytest.mark.asyncio
async def test_waiting_approval_pauses_lease_without_result_and_resumes_same_attempt():
    store = InMemoryTestRunStore()
    now = datetime.now(timezone.utc)
    run = _RunRecord(
        id="run-approval",
        project_id="project-1",
        suite_id="suite-1",
        mode_key="security_testing",
        session_id="session-1",
        created_at=now,
        updated_at=now,
    )
    item = _RunItemRecord(
        id="item-approval",
        run_id=run.id,
        case_id="case-1",
        case_version_id="version-1",
        position=1,
        created_at=now,
        updated_at=now,
    )
    await store.create_run(run, [item])
    claimed, attempt = (
        await store.claim_items(
            run_id=run.id,
            worker_id="worker-1",
            limit=1,
            lease_seconds=15,
            now=now,
        )
    )[0]
    running = await store.start_item(claimed.id, claimed.lease_token, now)

    waiting = await store.mark_waiting_approval(
        running.id,
        running.lease_token,
        approval_id="approval-1",
        tool_job_id="job-1",
        now=now,
    )
    recovered = await store.recover_all_expired(now.replace(year=now.year + 1))
    waiting_detail = await store.get_run(run.id)

    assert waiting.status == "waiting_approval"
    assert waiting.lease_expires_at is None
    assert waiting.approval_id == "approval-1"
    assert waiting.tool_job_id == "job-1"
    assert recovered == 0
    assert waiting_detail.run.status == "running"
    assert waiting_detail.run.stats.waiting_approval == 1
    assert waiting_detail.results == []
    assert waiting_detail.attempts[0].id == attempt.id
    assert waiting_detail.attempts[0].status == "waiting_approval"

    resumed = await store.resume_waiting_approval(
        waiting.id,
        approval_id="approval-1",
        lease_seconds=90,
        now=now + timedelta(minutes=5),
    )
    replayed_resume = await store.resume_waiting_approval(
        waiting.id,
        approval_id="approval-1",
        lease_seconds=90,
        now=now + timedelta(minutes=5),
    )
    restarted = await store.start_item(
        resumed.id,
        resumed.lease_token,
        now + timedelta(minutes=5),
    )
    restarted_detail = await store.get_run(run.id)
    result = await store.complete_item(
        restarted.id,
        restarted.lease_token,
        RunItemCompletion(
            status="passed",
            summary="approved execution passed",
            payload_hash="a" * 64,
        ),
        now + timedelta(minutes=5),
    )

    assert resumed.attempt_no == attempt.attempt_no
    assert resumed.lease_token == attempt.lease_token
    assert replayed_resume.attempt_no == attempt.attempt_no
    assert replayed_resume.lease_token == attempt.lease_token
    assert restarted.started_at == running.started_at
    assert restarted_detail.attempts[0].started_at == running.started_at
    assert result.status == "passed"


async def _seed_waiting_approval(store, *, approval_id="approval-1", job_id="job-1"):
    now = datetime.now(timezone.utc)
    run = _RunRecord(
        id="run-approval-recovery",
        project_id="project-1",
        suite_id="suite-1",
        mode_key="security_testing",
        session_id="session-approval-recovery",
        created_at=now,
        updated_at=now,
    )
    item = _RunItemRecord(
        id="item-approval-recovery",
        run_id=run.id,
        case_id="case-1",
        case_version_id="version-1",
        position=1,
        created_at=now,
        updated_at=now,
    )
    await store.create_run(run, [item])
    claimed, _ = (
        await store.claim_items(
            run_id=run.id,
            worker_id="worker-1",
            limit=1,
            lease_seconds=90,
            now=now,
        )
    )[0]
    running = await store.start_item(claimed.id, claimed.lease_token, now)
    waiting = await store.mark_waiting_approval(
        running.id,
        running.lease_token,
        approval_id=approval_id,
        tool_job_id=job_id,
        now=now,
    )
    return run, waiting


@pytest.mark.asyncio
async def test_denied_approval_finalizes_waiting_item_atomically_and_idempotently():
    store = InMemoryTestRunStore()
    run, waiting = await _seed_waiting_approval(store)
    service, _, _ = _components(store=store)
    payload = SimpleNamespace(
        approval_id="approval-1",
        tool_job_id="job-1",
        summary="operator denied security execution",
        error_message="operator denied security execution",
        actual={"approval_status": "denied"},
    )

    first = await service.finalize_denied_approval(waiting.id, payload)
    repeated = await service.finalize_denied_approval(waiting.id, payload)
    detail = await store.get_run(run.id)

    assert first.id == repeated.id
    assert first.status == "blocked"
    assert len(detail.results) == 1
    assert detail.items[0].status == "blocked"
    assert detail.attempts[0].status == "blocked"


@pytest.mark.asyncio
async def test_initialize_reconciles_denied_approval_after_process_restart():
    store = InMemoryTestRunStore()
    run, _ = await _seed_waiting_approval(store)
    approval = ToolApprovalRequest(
        id="approval-1",
        session_id=run.session_id,
        tool_key="security-scan-runner",
        tool_name="Security Scan Runner",
        reason="high risk profile",
        status=ToolApprovalStatus.denied,
        decision_note="operator denied before restart",
        created_at=datetime.now(timezone.utc),
        resolved_at=datetime.now(timezone.utc),
        metadata={"run_item_id": "item-approval-recovery", "tool_job_id": "job-1"},
    )
    sessions = _ApprovalSessions(approval)
    jobs = _ApprovalJobs()
    service, _, _ = _components(
        store=store,
        session_store=sessions,
        tool_job_service=jobs,
    )

    await service.initialize()
    detail = await store.get_run(run.id)

    assert detail.items[0].status == "blocked"
    assert len(detail.results) == 1
    assert detail.results[0].actual["approval_id"] == approval.id
    assert jobs.denied[0][0] == "job-1"


@pytest.mark.asyncio
async def test_cancel_reconciles_pending_approval_and_tool_job_idempotently():
    store = InMemoryTestRunStore()
    run, _ = await _seed_waiting_approval(store)
    approval = ToolApprovalRequest(
        id="approval-1",
        session_id=run.session_id,
        tool_key="security-scan-runner",
        tool_name="Security Scan Runner",
        reason="high risk profile",
        created_at=datetime.now(timezone.utc),
        metadata={"run_item_id": "item-approval-recovery", "tool_job_id": "job-1"},
    )
    sessions = _ApprovalSessions(approval)
    jobs = _ApprovalJobs()
    service, _, _ = _components(
        store=store,
        session_store=sessions,
        tool_job_service=jobs,
    )

    first = await service.cancel(run.id, "operator cancelled run")
    repeated = await service.cancel(run.id, "operator cancelled run")

    assert first.run.status == "cancelled"
    assert repeated.run.status == "cancelled"
    assert first.items[0].status == "cancelled"
    assert approval.status == ToolApprovalStatus.denied
    assert jobs.status == "cancelled"
    assert jobs.cancelled[0][0] == "job-1"
    assert len(jobs.cancelled) == 1
    persisted = await store.get_run(run.id)
    assert persisted.items[0].resource_cleanup_completed_at is not None


@pytest.mark.asyncio
async def test_initialize_reconciles_cancelled_resources_after_process_restart():
    store = InMemoryTestRunStore()
    run, _ = await _seed_waiting_approval(store)
    approval = ToolApprovalRequest(
        id="approval-1",
        session_id=run.session_id,
        tool_key="security-scan-runner",
        tool_name="Security Scan Runner",
        reason="high risk profile",
        created_at=datetime.now(timezone.utc),
        metadata={"run_item_id": "item-approval-recovery", "tool_job_id": "job-1"},
    )
    await store.cancel_run(
        run.id,
        "operator cancelled before external cleanup",
        datetime.now(timezone.utc),
    )
    sessions = _ApprovalSessions(approval)
    jobs = _ApprovalJobs()
    service, _, _ = _components(
        store=store,
        session_store=sessions,
        tool_job_service=jobs,
    )

    await service.initialize()

    assert approval.status == ToolApprovalStatus.denied
    assert jobs.status == "cancelled"
    assert jobs.cancelled[0][0] == "job-1"
    persisted = await store.get_run(run.id)
    assert persisted.items[0].resource_cleanup_completed_at is not None


@pytest.mark.asyncio
async def test_initialize_continues_cancelled_cleanup_when_approval_record_is_gone():
    store = InMemoryTestRunStore()
    run, _ = await _seed_waiting_approval(store)
    await store.cancel_run(run.id, "operator cancelled before restart", datetime.now(timezone.utc))
    sessions = InMemorySessionStore()
    now = datetime.now(timezone.utc)
    await sessions.save_session(SessionRecord(
        id=run.session_id,
        title="cancelled run session",
        status=SessionStatus.idle,
        session_mode=SessionMode.normal,
        runtime_mode=RuntimeMode.interactive,
        mode_key="security_testing",
        created_at=now,
        updated_at=now,
    ))
    jobs = _ApprovalJobs()
    service, _, _ = _components(store=store, session_store=sessions, tool_job_service=jobs)

    await service.initialize()

    detail = await store.get_run(run.id)
    assert detail.items[0].status == "cancelled"
    assert detail.items[0].resource_cleanup_completed_at is not None
    assert jobs.status == "cancelled"


@pytest.mark.asyncio
async def test_initialize_does_not_fail_for_waiting_item_without_approval_record():
    store = InMemoryTestRunStore()
    run, _ = await _seed_waiting_approval(store)
    sessions = InMemorySessionStore()
    jobs = _ApprovalJobs()
    service, _, _ = _components(store=store, session_store=sessions, tool_job_service=jobs)

    await service.initialize()

    detail = await store.get_run(run.id)
    assert detail.items[0].status == "waiting_approval"
    assert detail.items[0].resource_cleanup_completed_at is None
    assert jobs.status == "waiting_approval"


@pytest.mark.asyncio
async def test_initialize_continues_cancelled_cleanup_when_tool_job_record_is_gone():
    store = InMemoryTestRunStore()
    run, _ = await _seed_waiting_approval(store)
    await store.cancel_run(run.id, "operator cancelled before restart", datetime.now(timezone.utc))
    sessions = InMemorySessionStore()
    await sessions.save_approval(run.session_id, ToolApprovalRequest(
        id="approval-1", session_id=run.session_id,
        tool_key="security-scan-runner", tool_name="Security Scan Runner",
        reason="high risk profile", created_at=datetime.now(timezone.utc),
    ))
    jobs = ToolJobService(InMemoryToolJobStore())
    service, _, _ = _components(store=store, session_store=sessions, tool_job_service=jobs)

    await service.initialize()

    detail = await store.get_run(run.id)
    assert detail.items[0].status == "cancelled"
    assert detail.items[0].resource_cleanup_completed_at is not None
    assert (await sessions.list_approvals(run.session_id))[0].status == ToolApprovalStatus.denied


@pytest.mark.asyncio
async def test_startup_compensation_failure_is_retried_without_blocking_service():
    class UnavailableOnceToolJobStore(InMemoryToolJobStore):
        failures_remaining = 1

        async def get_job(self, job_id):
            if self.failures_remaining:
                self.failures_remaining -= 1
                raise ConnectionError("tool job store temporarily unavailable")
            return await super().get_job(job_id)

    store = InMemoryTestRunStore()
    run, _ = await _seed_waiting_approval(store)
    await store.cancel_run(run.id, "operator cancelled before restart", datetime.now(timezone.utc))
    job_store = UnavailableOnceToolJobStore()
    now = datetime.now(timezone.utc)
    await job_store.save_job(_ToolJobRecord(
        id="job-1", session_id=run.session_id, turn_id="turn-1", trace_id="trace-1",
        call_id="call-1", tool_key="security-scan-runner", tool_name="Security Scan Runner",
        status=ToolJobStatus.waiting_approval, created_at=now, updated_at=now,
    ))
    jobs = ToolJobService(job_store)
    service, _, _ = _components(
        store=store, session_store=InMemorySessionStore(), tool_job_service=jobs,
    )
    service._lease_reaper_interval_seconds = 0.05

    await service.initialize()
    assert (await store.get_run(run.id)).items[0].resource_cleanup_completed_at is None
    await service.start_lease_reaper()
    try:
        async with asyncio.timeout(3):
            while (await store.get_run(run.id)).items[0].resource_cleanup_completed_at is None:
                await asyncio.sleep(0.02)
    finally:
        await service.stop_lease_reaper()

    assert (await jobs.get_job("job-1")).status == ToolJobStatus.cancelled
