"""Real initial preparation/admission; no public route, model or domain execution.

Uses actual release verification, orchestrator, context assembly and isolated
PG/Redis. Configuration/retrieval/planning/object sources remain controlled doubles.
"""
import asyncio
from copy import deepcopy
from dataclasses import replace
from datetime import datetime, timezone
import importlib
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest
import pytest_asyncio

from src.application.models.model_runtime_service import ModelRuntimeService
from src.application.orchestration.framework_submission_service import FrameworkReleaseSubmissionLoader
from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
from src.application.skills.skill_runtime_service import SkillRuntimeService
from src.application.test_runs.controlled_case_admission import ControlledCaseAdmission
from src.application.test_runs.run_service import TestRunService as RunService
from src.infrastructure.postgres_runtime import postgres_connect
from src.registry.models import ModelRegistry
from src.registry.skills import SkillRegistry
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.controlled_case_task_input import parse_controlled_case_task_input
from tests.test_agent_task_dispatch import harness
from tests.test_controlled_case_admission import formal_case, pg_domain, prepare_domain, database_digest
from tests.test_controlled_case_runtime import assembly
from tests.test_framework_model_admission import model_configuration
from tests.test_framework_release_binding import current_source_release
from tests.test_framework_turn_context import build_assembly


@pytest_asyncio.fixture
async def initial(formal_case, current_source_release, tmp_path):
    s = formal_case
    config = model_configuration()
    registry = ModelRegistry(SimpleNamespace(list_active=lambda: [config], get_active=lambda key: config,
        get_default_active=lambda: config))
    models = ModelRuntimeService(registry, s.h.settings)
    p = assembly(s, tmp_path / "initial-assembly", models)
    p.parts.skill_registry = SkillRegistry()
    p.parts.skill_runtime_service = SkillRuntimeService(p.parts.skill_registry)
    p.runtime._turn_context_assembly = build_assembly(p.parts)
    loader = FrameworkReleaseSubmissionLoader(release_store=current_source_release[0],
        release_reference=current_source_release[1], agent_registry=p.parts.agent_registry, model_registry=registry,
        mode_keys=frozenset({s.detail.run.mode_key}), checkpoint_namespace="initial-case:v2", max_calls=8,
        max_tokens=100_000, deadline_seconds=300, runtime_kind="langgraph")
    capabilities = replace(FrameworkWorkerCapabilities.from_release(*current_source_release, deepagents_available=True),
        controlled_case_available=True)
    runs = RunService(store=s.d.runs, project_service=s.env.projects, suite_service=None,
        test_case_service=s.env.cases, session_store=s.h.store)
    kwargs = dict(run_service=runs,
        test_case_service=s.env.cases, session_service=s.h.sessions, session_store=s.h.store,
        admission=ControlledCaseAdmission(run_store=s.d.runs, case_store=s.d.cases, task_store=s.h.tasks),
        runtime=ControlledCaseRuntime(runtime_service=p.runtime), submission_loader=loader)
    return SimpleNamespace(s=s, p=p, config=config, capabilities=capabilities, kwargs=kwargs)


def service(h, **changes):
    cls = importlib.import_module("src.application.test_runs.controlled_case_submission").ControlledCaseSubmission
    return cls(**{**h.kwargs, **changes})


async def submit(h, instance=None, **changes):
    return await (instance or service(h)).submit(h.s.item.id,
        **{**dict(lease_token=h.s.item.lease_token, capabilities=h.capabilities), **changes})


@pytest.mark.asyncio
async def test_initial_service_freezes_original_context_and_admits_a_new_session_without_executing(initial):
    h, captured = initial, []
    original = h.kwargs["submission_loader"]
    async def load(session, request, command):
        assert await h.s.h.store.get_session(session.id) is None
        captured.append(deepcopy(session))
        return await original(session, request, command)
    task = await submit(h, service(h, submission_loader=load))
    assert task.operation == "case_execute" and task.status == "queued" and task.attempt_no == 0
    assert task.session_id == captured[0].id and task.session_id != h.s.session.id
    assert task.turn_id == str(uuid5(NAMESPACE_URL, f"case-run:{h.s.item.run_id}:{h.s.item.id}:{h.s.attempt.id}"))
    # Admission returns the public receipt; frozen Worker input stays in PG.
    assert "input" not in task.model_dump() and "input_payload" not in task.model_dump()
    with postgres_connect(h.s.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT input_payload FROM {h.s.h.tasks._tasks} WHERE id=%s", (task.id,))
        asset = parse_controlled_case_task_input(cur.fetchone()["input_payload"]["case_execution_input"])
    assert asset.schema_version == 4 and asset.graph_input.binding == task.runtime_binding
    assert asset.runtime_preparation.identity.snapshot_version == 1
    assert asset.context.execution_json()["project_id"] == h.s.detail.run.project_id
    assert asset.runtime_preparation.initial_state["context_bundle"]["attempt_id"] == h.s.attempt.id
    for marker in ("OBSERVATION_CONTEXT", "MEMORY_CONTEXT", "MCP_CONTEXT"):
        assert marker in asset.graph_input.system_prompt
    assert asset.graph_input.framework_messages[0]["data"]["additional_kwargs"]["source"] == "test_run.agent_execution"
    saved = await h.s.h.store.get_session(task.session_id)
    assert saved.messages == [] and saved.snapshot_count == 0
    assert [event.type for event in await h.s.h.store.list_events(task.session_id)] == ["session.created", "test_run.case_admitted"]
    budget = (await h.s.calls.snapshot(task.runtime_binding)).policy
    assert budget.model_configurations["primary"].fingerprint == task.runtime_binding.model_config_fingerprint
    assert h.s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_committed_initial_retry_reads_original_before_any_current_material_or_session_preparation(initial, monkeypatch):
    h = initial
    expected = await submit(h)
    await h.s.d.runs.cancel_run(h.s.item.run_id, "isolated cancel after admission", datetime.now(timezone.utc))
    before = database_digest(h.s)
    async def forbidden(*args, **kwargs):
        pytest.fail("An original receipt cannot reload current source or prepare another Session")
    port = service(h, submission_loader=forbidden)
    monkeypatch.setattr(h.kwargs["run_service"], "get_item", forbidden)
    monkeypatch.setattr(h.kwargs["session_service"], "_new_session_record", forbidden)
    monkeypatch.setattr(h.kwargs["runtime"], "prepare_input", forbidden)
    readers = replace(h.capabilities, controlled_case_available=False)
    actual = await submit(h, port, capabilities=readers)
    assert actual == expected and database_digest(h.s) == before and h.s.h.runtime.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["loader", "runtime"])
async def test_failed_initial_material_preparation_has_no_partial_session_or_admission(initial, monkeypatch, boundary, caplog):
    h, instance = initial, service(initial)
    async def unavailable(*args, **kwargs):
        raise ValueError("private-preparation-error-must-not-leak")
    if boundary == "loader":
        instance = service(h, submission_loader=unavailable)
    else:
        monkeypatch.setattr(h.kwargs["runtime"], "prepare_input", unavailable)
    before = database_digest(h.s)
    with pytest.raises(ValueError, match="^Controlled case initial preparation failed$") as caught:
        await submit(h, instance)
    assert caught.value.__suppress_context__ and "private-preparation-error-must-not-leak" not in caplog.text
    assert database_digest(h.s) == before and h.s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_racing_material_candidates_return_one_original_and_leave_no_candidate_sessions(initial):
    h, arrivals, drafts = initial, asyncio.Event(), []
    loader = h.kwargs["submission_loader"]
    async def both(session, request, command):
        drafts.append(session.id)
        if len(drafts) == 3:
            arrivals.set()
        await asyncio.wait_for(arrivals.wait(), timeout=15)
        return await loader(session, request, command)
    instance = service(h, submission_loader=both)
    receipts = await asyncio.gather(*(submit(h, instance) for _ in range(3)))
    assert len(drafts) == len(set(drafts)) == 3 and len({receipt.id for receipt in receipts}) == 1
    with postgres_connect(h.s.h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT id FROM {h.s.h.settings.database.postgres_session_table} WHERE id=ANY(%s)", (drafts,))
        assert [row["id"] for row in cur.fetchall()] == [receipts[0].session_id]
        for table in (h.s.h.tasks._tasks, h.s.calls.budgets_table, h.s.h.settings.database.postgres_task_outbox_table):
            cur.execute(f"SELECT count(*) AS n FROM {table}")
            assert cur.fetchone()["n"] == 1
    assert h.s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_concurrent_committed_receipt_outranks_current_material_unavailability(initial):
    h, originals = initial, []
    async def unavailable_after_commit(*args):
        originals.append(await submit(h))
        raise ValueError("private-concurrent-material-loss")
    actual = await submit(h, service(h, submission_loader=unavailable_after_commit))
    assert len(originals) == 1 and actual == originals[0] and h.s.h.runtime.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("unavailable", ["capability", "writer", "input_reader"])
async def test_initial_submission_does_not_infer_writer_or_input_format_permissions(initial, unavailable):
    h = initial
    caps = None if unavailable == "capability" else replace(h.capabilities,
        **({"controlled_case_available": False} if unavailable == "writer" else {"controlled_case_input_max_version": 3}))
    before = database_digest(h.s)
    with pytest.raises(TaskDeferred):
        await submit(h, capabilities=caps)
    assert database_digest(h.s) == before and h.s.h.runtime.calls == []


@pytest.mark.asyncio
async def test_cancellation_of_material_wait_cannot_create_a_session_when_loading_finishes(initial):
    h, entered, release = initial, asyncio.Event(), asyncio.Event()
    async def blocked(*args):
        entered.set()
        await release.wait()
        return await h.kwargs["submission_loader"](*args)
    instance = service(h, submission_loader=blocked)
    before = database_digest(h.s)
    pending = asyncio.create_task(submit(h, instance))
    try:
        await asyncio.wait_for(entered.wait(), timeout=15)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
    assert database_digest(h.s) == before and h.s.h.runtime.calls == []
