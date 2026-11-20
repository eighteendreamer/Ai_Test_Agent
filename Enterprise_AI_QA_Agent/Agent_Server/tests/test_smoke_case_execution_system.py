from __future__ import annotations

from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI

from src.api.routes.run_management import router
from src.application.test_runs.case_execution import CaseExecutionAdapter
from src.application.test_runs.execution_service import TestRunExecutionService as _TestRunExecutionService
from src.application.test_runs.run_service import TestRunService as _TestRunService
from src.modes.smoke_testing_mode.runtime import SmokeTestingModeRuntime
from src.runtime.tool_job_store import InMemoryToolJobStore
from src.application.runtime.tool_job_service import ToolJobService
from src.application.test_runs.run_store import InMemoryTestRunStore
from src.schemas.agent import ToolDescriptor
from src.schemas.case_management import (
    TestCaseAssertion as _TestCaseAssertion,
    TestCaseRecord as _TestCaseRecord,
    TestCaseSourceRef as _TestCaseSourceRef,
    TestCaseStep as _TestCaseStep,
    TestCaseVersionRecord as _TestCaseVersionRecord,
)
from src.schemas.project import ProjectRecord
from src.schemas.suite_management import (
    TestSuiteItemRecord as _TestSuiteItemRecord,
    TestSuiteRecord as _TestSuiteRecord,
)
from src.schemas.tool_runtime import ToolExecutionRecord


class _Projects:
    def __init__(self, project: ProjectRecord):
        self.project = project

    async def require_active(self, project_id: str):
        assert project_id == self.project.id
        return self.project

    async def get(self, project_id: str):
        assert project_id == self.project.id
        return self.project


class _Suites:
    def __init__(self, bundle):
        self.bundle = bundle

    async def get(self, suite_id: str):
        assert suite_id == self.bundle.suite.id
        return self.bundle


class _Cases:
    def __init__(self, case: _TestCaseRecord, version: _TestCaseVersionRecord):
        self.case = case
        self.version = version

    async def get_cases(self, ids):
        return {case_id: self.case for case_id in ids}

    async def get_versions(self, ids):
        return {version_id: self.version for version_id in ids}

    async def get_case(self, case_id: str):
        assert case_id == self.case.id
        return self.case

    async def get_version(self, version_id: str):
        assert version_id == self.version.id
        return self.version


class _Sessions:
    async def get_session(self, session_id: str):
        return SimpleNamespace(id=session_id, project_id="project-1")

    async def append_event(self, session_id: str, event):
        return None


@pytest.mark.asyncio
async def test_formal_smoke_case_run_reaches_loopback_runner_and_projects_verification():
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append(self.path)
            body = b'{"status":"ok"}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    target_url = f"http://127.0.0.1:{server.server_port}/health"

    now = datetime.now(timezone.utc)
    project = ProjectRecord(
        id="project-1",
        project_key="smoke",
        name="Smoke",
        status="active",
        created_at=now,
        updated_at=now,
    )
    case = _TestCaseRecord(
        id="case-1",
        project_id=project.id,
        case_key="smoke_health",
        title="Smoke health",
        mode_key="smoke_testing",
        case_type="health",
        lifecycle_status="active",
        active_version_id="version-1",
        created_at=now,
        updated_at=now,
    )
    version = _TestCaseVersionRecord(
        id="version-1",
        case_id=case.id,
        version=1,
        steps=[
            _TestCaseStep(
                order=1,
                action="GET health",
                data={"endpoint": target_url, "method": "GET"},
            )
        ],
        assertions=[_TestCaseAssertion(kind="status_code", expected=200)],
        test_data={},
        source_refs=[_TestCaseSourceRef(source_type="manual", source_id="smoke-source")],
        model_key="manual",
        prompt_version="manual-v1",
        skill_versions={"manual": "v1"},
        content_hash="a" * 64,
        created_at=now,
    )
    suite = _TestSuiteRecord(
        id="suite-1",
        project_id=project.id,
        name="Smoke suite",
        status="active",
        created_at=now,
        updated_at=now,
    )
    bundle = SimpleNamespace(
        suite=suite,
        items=[
            _TestSuiteItemRecord(
                id="suite-item-1",
                suite_id=suite.id,
                case_id=case.id,
                case_version_id=version.id,
                position=1,
                created_at=now,
            )
        ],
    )

    smoke = SmokeTestingModeRuntime()

    class _Runtime:
        def __init__(self):
            self.output = None

        async def execute(self, tool, call, context):
            assert tool.key == "smoke-suite-runner"
            self.output = await smoke.handle(call.arguments, context)
            return ToolExecutionRecord(
                call_id=call.id,
                tool_key=tool.key,
                tool_name=tool.name,
                status="completed",
                summary=str(self.output.get("summary") or ""),
                trace_id=context.trace_id,
                job_id="job-smoke-1",
                input=call.arguments,
                output=self.output,
            )

    runtime = _Runtime()
    jobs = ToolJobService(InMemoryToolJobStore())
    adapter = CaseExecutionAdapter(
        tool_resolver=lambda mode_key: ToolDescriptor(
            key="smoke-suite-runner",
            name="Smoke Suite Runner",
            description="test",
            category="execution",
            owner_mode_key=mode_key,
        ),
        runtime_service=runtime,
        tool_job_service=jobs,
    )
    store = InMemoryTestRunStore()
    run_service = _TestRunService(
        store=store,
        project_service=_Projects(project),
        suite_service=_Suites(bundle),
        test_case_service=_Cases(case, version),
        session_store=_Sessions(),
    )
    execution_service = _TestRunExecutionService(
        run_service=run_service,
        test_case_service=_Cases(case, version),
        adapter=adapter,
    )
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.state.test_run_service = run_service
    app.state.test_run_execution_service = execution_service

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            created = await client.post(
                "/api/v1/suites/suite-1/runs",
                json={"mode_key": "smoke_testing", "session_id": "session-1"},
            )
            assert created.status_code == 201, created.text
            run_id = created.json()["run"]["id"]

            claimed = await client.post(
                f"/api/v1/runs/{run_id}/claim",
                json={"worker_id": "worker-1", "limit": 1, "lease_seconds": 300},
            )
            assert claimed.status_code == 200, claimed.text
            claim = claimed.json()["claims"][0]

            completed = await client.post(
                f"/api/v1/run-items/{claim['item']['id']}/execute",
                json={"lease_token": claim["lease_token"]},
            )
            assert completed.status_code == 200, completed.text
            payload = completed.json()
            assert payload["status"] == "passed"
            assert payload["tool_job_id"] == "job-smoke-1"
            assert payload["verification_ids"]
            assert requests == ["/health"]
            assert runtime.output["run_result"]["verdict"] == "ready"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        assert not thread.is_alive()
