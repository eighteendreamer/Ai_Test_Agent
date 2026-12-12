from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import pytest_asyncio

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.framework_release import FrameworkReleaseReference
from tests.test_runtime_binding_contract import binding
from tests.test_framework_release_archive import release
from tests.test_agent_task_dispatch import harness
from tests.test_framework_model_admission import admission, submit
from tests.test_framework_model_reader_admission import database_state
from tests.test_framework_model_reader_admission import dispatcher, deliver
from tests.test_agent_v2_worker_contract import command


REFERENCE = {"schema_version": 1, "archive_sha256": "b" * 64,
    "size_bytes": 1234, "source_revision": "c" * 40}


@pytest_asyncio.fixture(autouse=True)
async def prepare_formal_project(request, monkeypatch):
    # Pure release/codec tests do not opt into a database fixture. For the
    # full-context test, select the project table before harness creates its FK.
    if "formal_project" not in request.fixturenames:
        yield None
        return
    from types import SimpleNamespace
    from uuid import uuid4
    from src.application.projects.project_service import ProjectService
    from src.application.projects.project_store import PostgresProjectStore
    from src.schemas.project import ProjectCreateRequest
    from tests import test_agent_task_dispatch as dispatch_module
    from tests.live_postgres_config import LivePostgresTestConfig
    from tests.test_live_postgres_concurrency import _drop_tables

    if not LivePostgresTestConfig().run_live_postgres_tests:
        pytest.skip("requires real PostgreSQL and Redis")
    settings = dispatch_module.get_settings().model_copy(deep=True)
    settings.database.postgres_project_table = f"agent_test_release_project_{uuid4().hex[:12]}"
    projects = ProjectService(store=PostgresProjectStore(settings))
    try:
        await projects.initialize()
        project = await projects.create(ProjectCreateRequest(project_key="full-context-project",
            name="Official Context Project", description="FROZEN_PROJECT_BODY",
            base_url="https://project.invalid", graph_scope_key="full-context-scope"),
            created_by="PRIVATE_PROJECT_AUTHOR")
        monkeypatch.setattr(dispatch_module, "get_settings", lambda: settings)
        yield SimpleNamespace(service=projects, project=project)
    finally:
        # Dependent harness fixtures drop their Session/FK before this table.
        _drop_tables(settings, [settings.database.postgres_project_table])


@pytest.fixture
def formal_project(prepare_formal_project):
    return prepare_formal_project


def prepare_submission(current_source_release, *, session_id="prepared-session", turn_id="prepared-turn", **changes):
    from datetime import datetime, timedelta, timezone
    from src.runtime.framework_submission_preparation import prepare_release_submission
    from tests.test_framework_model_admission import model_configuration

    store, reference = current_source_release
    now = datetime.now(timezone.utc)
    values = dict(binding_id="prepared-binding", session_id=session_id, turn_id=turn_id,
        checkpoint_namespace="prepared:v2", root_model_key="primary",
        model_configurations={"primary": model_configuration()}, max_calls=8, max_tokens=100_000,
        created_at=now, deadline_at=now + timedelta(minutes=5))
    values.update(changes)
    return prepare_release_submission(store, reference, **values)


def bind_captured_submission(captured, *, session_id, turn_id, binding_id, created_at):
    """Pure test preparer; real source/model acquisition already happened.

    Match the synchronous port's §175 boundary, rather than doing a subprocess
    release probe under its Session lock. External loaders retain their actual
    per-request acquisition tests and do not use this helper.
    """
    from src.schemas.framework_model_call import FrameworkModelBudget

    selected = RuntimeBinding.model_validate({**captured.binding.model_dump(mode="json", exclude={"fingerprint"}),
        "session_id": session_id, "turn_id": turn_id, "thread_id": turn_id,
        "binding_id": binding_id, "created_at": created_at})
    budget = FrameworkModelBudget.model_validate({**captured.model_budget.model_dump(mode="json"),
        "deadline_at": created_at + (captured.model_budget.deadline_at - captured.binding.created_at)})
    return replace(captured, binding=selected, model_budget=budget)


def test_submission_preparation_uses_real_release_and_model_materials(current_source_release, caplog):
    import hashlib
    import zipfile
    from src.schemas.framework_transcript import SUMMARY_CONTEXT_RUNTIME_VERSION
    from src.runtime.framework_release_archive import require_installed_release, verify_release

    store, reference = current_source_release
    require_installed_release(Path(__file__).resolve().parents[2], store, reference)
    prepared = prepare_submission(current_source_release)
    selected, budget = prepared.binding, prepared.model_budget
    manifest = verify_release(store, reference)
    assert selected.release_reference == reference and selected.runtime_kind == "deepagents"
    assert selected.runtime_version == SUMMARY_CONTEXT_RUNTIME_VERSION and selected.thread_id == selected.turn_id
    assert selected.prompt_version == selected.skill_version == "release:" + reference.archive_sha256
    assert selected.tool_schema_version == "sha256:" + manifest.files["release/tools.json"].sha256
    assert selected.dependency_lock_sha256 == manifest.files["uv.lock"].sha256
    assert budget.schema_version == 2 and budget.model_configurations["primary"].fingerprint == selected.model_config_fingerprint
    with zipfile.ZipFile(store / (reference.archive_sha256 + ".zip")) as archive:
        assert hashlib.sha256(archive.read("release/tools.json")).hexdigest() in selected.tool_schema_version
        assert archive.read("Agent_Server/src/application/prompting/prompt_assembly_service.py")
        assert any(name.startswith("Agent_Server/src/SKILLS/") and name.endswith("SKILL.md") for name in archive.namelist())
    assert "synthetic-private-material" not in budget.model_dump_json() and "synthetic-private-material" not in caplog.text


@pytest.mark.parametrize("change", ["missing_root", "mapping_identity", "inactive", "embedding_only",
    "invalid_profile", "zero_limit", "deadline", "naive_creation"])
def test_submission_preparation_rejects_invalid_models_and_limits_before_archive_access(tmp_path, monkeypatch,
        caplog, change):
    from datetime import datetime, timedelta, timezone
    from src.runtime import framework_submission_preparation as module
    from tests.test_framework_model_admission import model_configuration

    def unexpected(*args):
        pytest.fail("Invalid model or budget must fail before the archive probe")

    monkeypatch.setattr(module, "require_installed_release", unexpected)
    changes = {}
    if change == "missing_root":
        changes["root_model_key"] = "private-missing-model"
    elif change == "mapping_identity":
        changes["model_configurations"] = {"other": model_configuration()}
    elif change == "inactive":
        changes["model_configurations"] = {"primary": model_configuration(is_active=False)}
    elif change == "embedding_only":
        changes["model_configurations"] = {"primary": model_configuration(applications=["embedding_retrieval"])}
    elif change == "invalid_profile":
        changes["model_configurations"] = {"primary": model_configuration().model_copy(update={"request_profile": {
            "future_field": "private-format-diagnostic"}})}
    elif change == "zero_limit":
        changes["max_calls"] = 0
    elif change == "deadline":
        changes["deadline_at"] = datetime.now(timezone.utc) - timedelta(minutes=1)
    else:
        changes["created_at"] = datetime(2030, 1, 1)
    with pytest.raises(ValueError, match="Framework release submission preparation failed") as caught:
        prepare_submission((tmp_path, REFERENCE), **changes)
    assert caught.value.__suppress_context__
    records = [row for row in caplog.records if row.message == "framework_submission_preparation_failed"]
    assert len(records) == 1 and records[0].status == "models" and records[0].exc_info is None
    assert records[0].error_type in {"KeyError", "ValueError", "ValidationError", "TypeError", "PydanticSerializationError"}
    assert all(value not in caplog.text + str(caught.value) for value in (
        "synthetic-private-material", "private-missing-model", "private-format-diagnostic", "models.invalid"))
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("change", ["missing", "corrupt", "different_source"])
def test_submission_preparation_never_falls_back_from_missing_or_wrong_archive(tmp_path, release, caplog, change):
    store, reference = release
    if change == "different_source":
        from src.runtime.framework_release_archive import archive_release

        # This source really predates the preparation port; future HEAD must
        # not silently turn the negative sample into the current release.
        store = tmp_path / "stale-source"
        reference = archive_release(Path(__file__).resolve().parents[2], store,
            revision="b8a5f2604cfa8ccee53b29a41f515810e7211458")
    else:
        store = tmp_path / "private-store"
        store.mkdir()
        if change == "corrupt":
            (store / (reference.archive_sha256 + ".zip")).write_bytes(b"synthetic corrupt archive")
    with pytest.raises(ValueError, match="Framework release submission preparation failed"):
        prepare_submission((store, reference))
    records = [row for row in caplog.records if row.message == "framework_submission_preparation_failed"]
    assert len(records) == 1 and records[0].status == "release" and records[0].exc_info is None
    assert all(value not in caplog.text for value in ("private-store", "synthetic-private-material", "models.invalid"))


def test_submission_preparation_captures_all_models_before_the_installation_probe(current_source_release, monkeypatch):
    from src.runtime import framework_submission_preparation as module
    from src.schemas.model_config import ModelInvocationParameters
    from tests.test_framework_model_admission import model_configuration

    primary = model_configuration()
    summary = model_configuration(key="summary", transport="openai_responses", temperature=.5)
    expected = {config.key: ModelInvocationParameters.from_configuration(config) for config in (primary, summary)}
    original = module.require_installed_release

    def verify(*args):
        for config in (primary, summary):
            config.temperature = .75
            config.model_id = "changed-during-probe"
        return original(*args)

    monkeypatch.setattr(module, "require_installed_release", verify)
    prepared = prepare_submission(current_source_release, model_configurations={"primary": primary, "summary": summary})
    assert prepared.model_budget.model_configurations == expected
    assert prepared.binding.model_config_fingerprint == expected["primary"].fingerprint
    assert set(prepared.model_budget.model_config_fingerprints) == {"primary", "summary"}


def test_submission_preparation_does_not_emit_private_serializer_diagnostics(tmp_path, caplog):
    import warnings
    from tests.test_framework_model_admission import model_configuration

    configuration = model_configuration().model_copy(update={"request_profile": {
        "future_field": "synthetic-private-material"}})
    with warnings.catch_warnings(record=True) as diagnostics:
        warnings.simplefilter("always")
        with pytest.raises(ValueError, match="Framework release submission preparation failed"):
            prepare_submission((tmp_path, REFERENCE), model_configurations={"primary": configuration})
    assert diagnostics == []
    assert "synthetic-private-material" not in caplog.text


def test_previous_source_budget_reader_preserves_v1_and_defers_snapshots(tmp_path):
    from datetime import datetime, timezone
    from src.runtime.framework_release_archive import archive_release, restore_release
    from src.schemas.framework_model_call import FrameworkModelBudget
    from src.schemas.model_config import ModelInvocationParameters
    from tests.test_framework_model_admission import model_configuration

    store = tmp_path / "previous-budget-store"
    reference = archive_release(Path(__file__).resolve().parents[2], store,
        revision="b8a5f2604cfa8ccee53b29a41f515810e7211458")
    restored = tmp_path / "previous-budget-reader"
    restore_release(store, reference, restored)
    snapshot = ModelInvocationParameters.from_configuration(model_configuration())
    budget = FrameworkModelBudget(max_calls=8, max_tokens=100_000,
        deadline_at=datetime(2030, 1, 1, tzinfo=timezone.utc), model_config_fingerprints={"primary": snapshot.fingerprint})
    v2 = FrameworkModelBudget(**{**budget.model_dump(), "schema_version": 2,
        "model_configurations": {"primary": snapshot}})
    path = tmp_path / "budget-wires.json"
    path.write_text(json.dumps([budget.model_dump(mode="json"), v2.model_dump(mode="json")]), encoding="utf-8")
    probe = '''
import json, pathlib, sys
root = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root / 'Agent_Server'))
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.schemas.framework_model_call import FrameworkModelBudget
from src.runtime.task_deferred import TaskDeferred
old, new = json.loads(pathlib.Path(sys.argv[2]).read_bytes())
caps = FrameworkWorkerCapabilities('a' * 64, True)
caps.require_model_ledger_format('budget', old)
assert FrameworkModelBudget.model_validate(old).model_dump(mode='json') == old
for wire in (new, {**new, 'schema_version': 1}):
    try:
        caps.require_model_ledger_format('budget', wire)
    except TaskDeferred as exc:
        assert str(exc) == 'framework_model_budget_format_unavailable'
    else:
        raise AssertionError('Old budget reader accepted unsupported snapshot fields')
loaded = [pathlib.Path(item.__file__).resolve() for name, item in sys.modules.items()
    if name.startswith('src.') and getattr(item, '__file__', None)]
assert loaded and all(path.is_relative_to(root) for path in loaded)
print('previous_source_v1_unchanged_v2_snapshot_deferred')
'''
    result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(restored), str(path)],
        cwd=restored, capture_output=True, timeout=120)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert b"previous_source_v1_unchanged_v2_snapshot_deferred" in result.stdout


def test_restored_current_source_prepares_a_release_submission_in_a_fresh_process(tmp_path, current_source_release):
    from src.runtime.framework_release_archive import restore_release

    store, reference = current_source_release
    restored = tmp_path / "current-preparation-source"
    restore_release(store, reference, restored)
    path = tmp_path / "reference.json"
    path.write_text(reference.model_dump_json(), encoding="utf-8")
    probe = '''
import json, pathlib, sys
from datetime import datetime, timedelta, timezone
root = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root / 'Agent_Server'))
from src.runtime.framework_submission_preparation import prepare_release_submission
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.schemas.model_config import ModelConfigRecord
reference = json.loads(pathlib.Path(sys.argv[3]).read_bytes())
now = datetime.now(timezone.utc)
config = ModelConfigRecord(key='primary', name='Isolated configuration', provider='openai',
    transport='openai_chat_completions', model_id='fixture-model', api_base_url='https://models.invalid/v1', is_active=True)
prepared = prepare_release_submission(pathlib.Path(sys.argv[2]), reference, binding_id='restored-binding',
    session_id='restored-session', turn_id='restored-turn', checkpoint_namespace='restored:v2',
    root_model_key='primary', model_configurations={'primary': config}, max_calls=8, max_tokens=100_000,
    created_at=now, deadline_at=now+timedelta(minutes=5))
caps = FrameworkWorkerCapabilities.from_release(pathlib.Path(sys.argv[2]), reference, deepagents_available=True)
caps.require(prepared.binding, operation='message')
caps.require_model_ledger_format('budget', prepared.model_budget.model_dump(mode='json'))
assert prepared.binding.prompt_version == prepared.binding.skill_version == 'release:'+reference['archive_sha256']
assert prepared.binding.model_config_fingerprint == prepared.model_budget.model_configurations['primary'].fingerprint
assert prepared.model_budget.schema_version == 2
loaded = [pathlib.Path(item.__file__).resolve() for name, item in sys.modules.items()
    if name.startswith('src.') and getattr(item, '__file__', None)]
assert loaded and all(path.is_relative_to(root) for path in loaded)
assert 'src.runtime.framework_submission_preparation' in sys.modules
print('restored_source_submission_prepared_and_readable')
'''
    environment = {name: os.environ[name] for name in ("SYSTEMROOT", "WINDIR", "PATH", "TEMP", "TMP") if name in os.environ}
    result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(restored), str(store), str(path)],
        cwd=restored, env=environment, capture_output=True, timeout=120)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert b"restored_source_submission_prepared_and_readable" in result.stdout


@pytest.mark.asyncio
async def test_prepared_release_binding_and_semantic_configuration_commit_in_the_original_admission(admission,
        isolate_recovery_stores, current_source_release):
    from tests.test_framework_model_admission import counts
    from tests.test_runtime_binding_persistence import make_command

    h = admission
    prepared = prepare_submission(current_source_release, session_id=h.session_id, turn_id=h.binding.turn_id,
        binding_id=h.binding.binding_id)
    h.binding, h.budget = prepared.binding, prepared.model_budget
    h.command = make_command(h, h.binding)
    task = await submit(h)
    assert counts(h) == dict(tasks=1, owners=1, outbox=1, budgets=1, messages=1)
    capabilities = FrameworkWorkerCapabilities.from_release(*current_source_release, deepagents_available=True)
    capabilities.require(h.binding, operation="message")
    claimed = await h.tasks.claim(task.id, worker_id="prepared-binding-reader", expected_binding=h.binding,
        framework_capabilities=capabilities, check_model_ledger=True)
    assert claimed.runtime_owner.binding == h.binding and claimed.attempt_no == 1
    assert (await h.calls.snapshot(h.binding)).policy == prepared.model_budget
    await h.tasks.finish(claimed, status="cancelled", error_code="prepared_binding_contract_probe")
    assert (await h.tasks.get(task.id)).runtime_binding == h.binding and h.runtime.calls == []


def prepared_dispatcher(h, source_release, prepare, *, loader=None):
    from src.application.orchestration.agent_task_dispatcher import AgentTaskDispatcher

    dispatcher = AgentTaskDispatcher(h.settings, h.tasks, h.sessions, h.resources,
        framework_capabilities=FrameworkWorkerCapabilities.from_release(*source_release, deepagents_available=True),
        framework_model_calls=h.calls, framework_submission_preparer=prepare, framework_submission_loader=loader)
    h.app.state.agent_task_dispatcher = dispatcher
    h.sessions.set_agent_task_dispatcher(dispatcher)
    return dispatcher


@pytest.mark.asyncio
async def test_http_prepared_submission_serializes_first_binding_and_reuses_it_after_route_changes(
        admission, isolate_recovery_stores, current_source_release, monkeypatch):
    import asyncio
    import httpx
    from tests.test_agent_task_dispatch import payload
    from tests.test_framework_model_admission import counts

    h = admission
    prepared = []
    from src.runtime import framework_submission_preparation
    from tests.test_framework_submission_loading import require_unlocked_session

    verify = framework_submission_preparation.require_installed_release
    probes = []

    def verify_outside_admission(*args, **kwargs):
        # Actual PG NOWAIT proves source acquisition precedes the Session lock;
        # a faster machine cannot conceal an invalid synchronous fixture.
        require_unlocked_session(h)
        probes.append("outside_admission")
        return verify(*args, **kwargs)

    monkeypatch.setattr(framework_submission_preparation, "require_installed_release", verify_outside_admission)
    captured = prepare_submission(current_source_release)

    def prepare(session, request, command):
        assert session.id == command.session_id == request.session_id
        assert request.turn_id == command.turn_id and request.model_key == "primary"
        value = bind_captured_submission(captured, session_id=command.session_id, turn_id=command.turn_id,
            binding_id="http-" + command.task_id, created_at=command.created_at)
        prepared.append(value)
        return value

    dispatcher = prepared_dispatcher(h, current_source_release, prepare)
    body = payload("prepared HTTP input", key="prepared-http", model_key="primary").model_dump(mode="json")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        responses = await asyncio.gather(*(client.post(f"/sessions/{h.session_id}/messages", json=body)
            for _ in range(8)))
        assert [response.status_code for response in responses] == [202] * 8
        assert len({response.json()["task"]["id"] for response in responses}) == 1
        task_id = responses[0].json()["task"]["id"]
        # Same API idempotency identity survives removing the new admission
        # route; retrying must not create an unbound second Turn.
        h.app.state.agent_task_dispatcher = h.dispatcher
        retry = await client.post(f"/sessions/{h.session_id}/messages", json=body)
        assert retry.status_code == 202 and retry.json()["task"]["id"] == task_id
        h.app.state.agent_task_dispatcher = dispatcher
        conflict = await client.post(f"/sessions/{h.session_id}/messages", json={**body, "content": "different"})
        assert conflict.status_code == 409
    assert len(prepared) == 1 and h.runtime.calls == []
    assert probes == ["outside_admission"]
    assert counts(h) == dict(tasks=1, owners=1, outbox=1, budgets=1, messages=1)
    task = await h.tasks.get(task_id)
    assert task.runtime_binding == prepared[0].binding and task.turn_id == prepared[0].binding.turn_id
    assert (await h.calls.snapshot(task.runtime_binding)).policy == prepared[0].model_budget
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT stream,payload FROM {h.settings.database.postgres_task_outbox_table}")
        row = cur.fetchone()
        cur.execute(f"SELECT input_hash,input_payload FROM {h.settings.database.postgres_agent_task_table}")
        original = cur.fetchone()
    assert original["input_hash"] == h.tasks._v2_input_hash(original["input_payload"], task.runtime_binding,
        prepared[0].model_budget)
    assert row["stream"] == h.settings.orchestration.agent_task_v2_stream
    assert row["payload"]["schema_version"] == 2
    assert row["payload"]["runtime_binding"] == task.runtime_binding.model_dump(mode="json")
    session = await h.store.get_session(h.session_id)
    assert session.messages[0].metadata["turn_id"] == task.turn_id
    assert session.messages[0].metadata["context_eligible"] is False


@pytest.mark.asyncio
async def test_http_legacy_retry_after_installing_preparer_does_not_rebind(admission,
        isolate_recovery_stores, current_source_release):
    import httpx
    from tests.test_agent_task_dispatch import payload
    from tests.test_framework_model_admission import counts

    h = admission
    body = payload(key="legacy-first").model_dump(mode="json")

    def unexpected(*args):
        pytest.fail("An accepted legacy request must not acquire a new runtime binding")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        first = await client.post(f"/sessions/{h.session_id}/messages", json=body)
        prepared_dispatcher(h, current_source_release, unexpected)
        retry = await client.post(f"/sessions/{h.session_id}/messages", json=body)
    assert first.status_code == retry.status_code == 202
    assert first.json()["task"]["id"] == retry.json()["task"]["id"]
    assert counts(h) == dict(tasks=1, owners=0, outbox=1, budgets=0, messages=1)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["preparation", "identity", "budget", "stage", "event"])
async def test_http_prepared_submission_rolls_back_every_admission_fact_and_can_retry(admission,
        isolate_recovery_stores, current_source_release, monkeypatch, caplog, failure):
    import httpx
    from tests.test_agent_task_dispatch import payload
    from tests.test_framework_model_admission import counts
    from src.runtime import framework_message_stages
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls

    h = admission
    fail = True
    captured = prepare_submission(current_source_release)

    def prepare(session, request, command):
        if failure == "preparation" and fail:
            raise ValueError("synthetic-private-preparer-input")
        selected_session = "foreign-session" if failure == "identity" and fail else session.id
        return bind_captured_submission(captured, session_id=selected_session, turn_id=command.turn_id,
            binding_id="rollback-" + command.task_id, created_at=command.created_at)

    def after(original):
        def injected(*args, **kwargs):
            result = original(*args, **kwargs)
            if fail:
                raise ValueError("controlled admission failure")
            return result
        return injected

    if failure == "budget":
        monkeypatch.setattr(PostgresFrameworkModelCalls, "freeze_submission", after(PostgresFrameworkModelCalls.freeze_submission))
    elif failure == "stage":
        monkeypatch.setattr(framework_message_stages, "admit_message_stage", after(framework_message_stages.admit_message_stage))
    elif failure == "event":
        monkeypatch.setattr(h.tasks, "_event", after(h.tasks._event))
    prepared_dispatcher(h, current_source_release, prepare)
    body = payload(key="rollback-prepared").model_dump(mode="json")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        response = await client.post(f"/sessions/{h.session_id}/messages", json=body)
        assert response.status_code in {400, 409}
        assert counts(h) == dict(tasks=0, owners=0, outbox=0, budgets=0, messages=0)
        assert await h.store.list_events(h.session_id) == []
        assert "synthetic-private-preparer-input" not in response.text + caplog.text
        fail = False
        retry = await client.post(f"/sessions/{h.session_id}/messages", json=body)
    assert retry.status_code == 202
    assert counts(h) == dict(tasks=1, owners=1, outbox=1, budgets=1, messages=1)


@pytest.mark.asyncio
async def test_explicit_preparer_can_keep_an_ineligible_mode_on_the_original_legacy_stream(admission,
        isolate_recovery_stores, current_source_release):
    from tests.test_agent_task_dispatch import payload
    from tests.test_framework_model_admission import counts

    h = admission
    dispatcher = prepared_dispatcher(h, current_source_release, lambda *args: None)
    receipt = await dispatcher.submit(h.session_id, payload(key="excluded-mode"))
    assert receipt.task.runtime_binding is None
    assert counts(h) == dict(tasks=1, owners=0, outbox=1, budgets=0, messages=1)
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT stream,payload FROM {h.settings.database.postgres_task_outbox_table}")
        row = cur.fetchone()
    assert row["stream"] == h.settings.orchestration.agent_task_stream and row["payload"]["schema_version"] == 1


@pytest.mark.asyncio
async def test_disabled_new_turn_admission_never_invokes_the_installed_preparer(admission,
        isolate_recovery_stores, current_source_release):
    from tests.test_agent_task_dispatch import payload

    h = admission

    def unexpected(*args):
        pytest.fail("Disabling new Turns must prevent preparation without removing bound execution capability")

    dispatcher = prepared_dispatcher(h, current_source_release, unexpected)
    h.settings.deep_agents.new_turns_enabled = False
    receipt = await dispatcher.submit(h.session_id, payload(key="disabled-preparer"))
    assert receipt.task.runtime_binding is None


@pytest.mark.asyncio
@pytest.mark.parametrize("unsupported", ["absent", "release", "budget", "runtime"])
async def test_prepared_http_writer_cannot_bypass_explicit_compatible_reader_capabilities(admission,
        isolate_recovery_stores, current_source_release, unsupported):
    import httpx
    from tests.test_agent_task_dispatch import payload
    from tests.test_framework_model_admission import counts

    h = admission
    captured = prepare_submission(current_source_release)

    def prepare(session, request, command):
        return bind_captured_submission(captured, session_id=session.id, turn_id=command.turn_id,
            binding_id="capabilities-" + command.task_id, created_at=command.created_at)

    dispatcher = prepared_dispatcher(h, current_source_release, prepare)
    capabilities = dispatcher._framework_capabilities
    dispatcher.set_framework_capabilities(None if unsupported == "absent" else replace(capabilities, **{
        "release_reference": None} if unsupported == "release" else {
        "model_budget_max_version": 1} if unsupported == "budget" else {"deepagents_available": False}))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        response = await client.post(f"/sessions/{h.session_id}/messages", json=payload().model_dump(mode="json"))
    assert response.status_code == 400 and response.json()["detail"] == "Framework message preparation failed"
    assert counts(h) == dict(tasks=0, owners=0, outbox=0, budgets=0, messages=0)


@pytest.mark.asyncio
async def test_prepared_http_retry_after_commit_loses_ack_does_not_prepare_again(admission,
        isolate_recovery_stores, current_source_release, monkeypatch):
    from tests.test_agent_task_dispatch import payload
    from tests.test_framework_model_admission import counts

    h = admission
    prepared = []
    captured = prepare_submission(current_source_release)

    def prepare(session, request, command):
        assert not prepared, "A retry after commit must not re-read mutable release/model inputs"
        value = bind_captured_submission(captured, session_id=session.id, turn_id=command.turn_id,
            binding_id="lost-ack-" + command.task_id, created_at=command.created_at)
        prepared.append(value)
        return value

    dispatcher = prepared_dispatcher(h, current_source_release, prepare)
    original = h.tasks.submit_prepared_message
    committed = []

    async def lost_ack(*args, **kwargs):
        value = await original(*args, **kwargs)
        committed.append(value)
        raise RuntimeError("controlled post-commit lost acknowledgement")

    monkeypatch.setattr(h.tasks, "submit_prepared_message", lost_ack)
    with pytest.raises(RuntimeError, match="controlled post-commit"):
        await dispatcher.submit(h.session_id, payload(key="lost-prepared-ack"))
    monkeypatch.setattr(h.tasks, "submit_prepared_message", original)
    retry = await dispatcher.submit(h.session_id, payload(key="lost-prepared-ack"))
    assert retry.task == committed[0] and len(prepared) == 1
    assert counts(h) == dict(tasks=1, owners=1, outbox=1, budgets=1, messages=1)


@pytest.mark.asyncio
async def test_prepared_api_idempotency_is_not_an_execution_digest_bypass(admission,
        isolate_recovery_stores, current_source_release):
    from src.infrastructure.redis_task_queue import QueuedTask
    from tests.test_agent_task_dispatch import payload

    h = admission
    captured = prepare_submission(current_source_release)

    def prepare(session, request, command):
        return bind_captured_submission(captured, session_id=session.id, turn_id=command.turn_id,
            binding_id="digest-" + command.task_id, created_at=command.created_at)

    dispatcher = prepared_dispatcher(h, current_source_release, prepare)
    receipt = await dispatcher.submit(h.session_id, payload(key="execution-digest"))
    with postgres_connect(h.settings) as conn, conn.cursor() as cur:
        cur.execute(f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table}")
        wire = cur.fetchone()["payload"]
        # Controlled corruption of this fixture's original proof. Returning an
        # idempotent receipt is not permission to execute an altered task.
        cur.execute(f"UPDATE {h.settings.database.postgres_agent_task_table} SET input_hash=%s WHERE id=%s",
            ("0" * 64, receipt.task.id))
    await dispatcher.handle_v2(QueuedTask("corrupt-prepared", wire), worker_id="digest-check")
    task = await h.tasks.get(receipt.task.id)
    assert task.status == "recovery_required" and h.runtime.calls == []
    assert (await h.calls.snapshot(task.runtime_binding)).reserved_calls == 0


def full_context_components(directory, projects):
    import shutil
    from src.application.skills.skill_runtime_service import SkillRuntimeService
    from src.registry.modes import ModeRegistry
    from src.registry.skills import SkillRegistry
    from tests.test_framework_turn_context import assembly_components

    parts = assembly_components(directory)
    parts.project_service = projects
    source_skills = SkillRegistry().skills_root
    for key in ModeRegistry().get("code_review").default_skill_keys:
        if key != "tdd-review":
            shutil.copytree(source_skills / key, parts.skill_registry.skills_root / key)
    parts.skill_registry = SkillRegistry(skills_root=parts.skill_registry.skills_root)
    parts.skill_runtime_service = SkillRuntimeService(parts.skill_registry)
    return parts


def full_context_runtime(settings, parts, models, jobs, provider, calls, store, *, legacy=False):
    from src.application.deep_agents.runtime_adapter import DeepAgentRuntimeAdapter
    from src.application.models.framework_model_call_policy import FrameworkModelCallPolicy
    from src.application.runtime.runtime_service import RuntimeService
    from src.application.runtime.tool_runtime_service import ToolRuntimeService
    from src.graph.builder import build_agent_graph
    from src.runtime.control import RuntimeControlRegistry
    from src.runtime.framework_approval_projection import FrameworkApprovalProjection
    from src.runtime.framework_approval_continuation import FrameworkApprovalContinuation
    from tests.test_framework_turn_context import build_assembly

    tools = ToolRuntimeService(tool_job_service=jobs)
    control = RuntimeControlRegistry()
    assembly = build_assembly(parts)
    graph = (build_agent_graph(**{key: getattr(parts, key) for key in (
        "agent_registry", "tool_registry", "model_registry", "skill_registry", "skill_runtime_service",
        "memory_runtime_service", "mcp_runtime_service", "test_case_embedding_service", "permission_service",
        "prompt_assembly_service")}, model_runtime_service=models, tool_runtime_service=tools,
        runtime_control=control, tool_job_service=jobs, turn_context_assembly=assembly) if legacy else None)
    owned = (None if legacy else DeepAgentRuntimeAdapter(model_resolver=models.resolve_langchain_chat_model,
        checkpointer_factory=provider.open, model_call_policy=FrameworkModelCallPolicy(
            calls=calls, model_config_resolver=models.get_model_config)))
    return RuntimeService(graph=graph, model_runtime_service=models, tool_runtime_service=tools,
        tool_registry=parts.tool_registry, runtime_control=control, tool_job_service=jobs,
        framework_approval_projection=FrameworkApprovalProjection(settings, sessions=store, jobs=jobs),
        framework_approval_continuation=FrameworkApprovalContinuation(settings, sessions=store, jobs=jobs),
        deep_agent_enabled=not legacy, deep_agent_new_turns_enabled=False, deep_agent_bound_runtime_adapter=owned,
        turn_context_assembly=assembly, permission_service=parts.permission_service,
        agent_registry=parts.agent_registry, skill_registry=parts.skill_registry,
        deep_agent_governed_tools_enabled=True)


def _run_release_context_worker(settings, prefix, configuration, source_release, directory, result_key, legacy,
        approval_mode=False, pause_key=None, kill_point="before_execution", result_only=False):
    """Reconstruct both actual runtimes; only retrieval/provider ports are local fixtures."""
    import asyncio
    import os
    from types import SimpleNamespace
    from redis.asyncio import Redis
    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from src.application.models.model_runtime_service import ModelRuntimeService
    from src.application.projects.project_service import ProjectService
    from src.application.projects.project_store import PostgresProjectStore
    from src.application.runtime.tool_job_service import ToolJobService
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore
    from src.runtime.redis_task_worker import RedisTaskWorker
    from src.runtime.resource_lease_manager import RedisResourceLeaseManager
    from tests.test_agent_task_dispatch import build_services, Runtime

    async def run():
        redis = Redis.from_url(settings.database.redis_url, decode_responses=True)
        resources = RedisResourceLeaseManager(settings.database.redis_url, key_prefix=prefix, client=redis)
        await resources.connect()
        store, tasks, sessions, dispatcher = build_services(settings, Runtime(), resources)
        projects = ProjectService(store=PostgresProjectStore(settings))
        sessions._project_service = projects
        parts = full_context_components(directory, projects)
        models = ModelRuntimeService(SimpleNamespace(get_runtime_config=lambda key: configuration), settings)
        jobs = ToolJobService(PostgresToolJobStore(settings))
        provider = DeepAgentCheckpointProvider(settings)
        calls = PostgresFrameworkModelCalls(settings)
        sessions._runtime_service = full_context_runtime(settings, parts, models, jobs, provider, calls, store, legacy=legacy)
        if approval_mode:
            async def wait_for_kill(task_id):
                await redis.set(f"{pause_key}:entered", json.dumps({"pid": os.getpid(), "task_id": task_id,
                    "kill_point": kill_point}))
                # The parent must kill this process; release is only for bounded cleanup.
                async with asyncio.timeout(120):
                    while not await redis.get(f"{pause_key}:release"):
                        await asyncio.sleep(.05)

            async def inspect_value(arguments, context):
                from src.runtime.execution_context import current_framework_owner

                owner = current_framework_owner()
                assert owner is not None
                await redis.rpush(f"{prefix}:release-approval-effects", json.dumps({
                    "task_id": owner.task_id, "job_id": context.tool_job_id, "arguments": arguments}))
                if pause_key and kill_point == "unknown_effect":
                    await wait_for_kill(owner.task_id)
                return {"status": "completed", "summary": "RELEASE_APPROVAL_TOOL_EVIDENCE",
                    "value": arguments["value"]}

            sessions._runtime_service._tool_runtime_service._handlers["inspect_value"] = inspect_value
            if pause_key and kill_point == "before_execution":
                original_approval_execution = sessions.execute_claimed_approval

                async def gated_approval_execution(task, *, ownership_monitor):
                    await wait_for_kill(task.id)
                    return await original_approval_execution(task, ownership_monitor=ownership_monitor)

                sessions.execute_claimed_approval = gated_approval_execution
            elif pause_key and kill_point == "before_asset":
                from src.runtime.framework_runtime_results import FrameworkRuntimeResults
                from src.schemas.framework_runtime_result import FrameworkRuntimeResult

                async def before_asset(self, owner, **kwargs):
                    # Exact comparison oracle only; recovery never receives it.
                    await redis.set(f"{prefix}:release-approval-result-oracle", json.dumps({
                        "runtime_result": FrameworkRuntimeResult.from_result(kwargs["runtime_result"]).model_dump(mode="json"),
                        "verification_results": [item.model_dump(mode="json") for item in kwargs["verification_results"]]}))
                    await wait_for_kill(owner.task_id)
                    raise AssertionError("Original Worker must be killed before result asset persistence")

                FrameworkRuntimeResults.freeze = before_asset
        if result_only:
            def forbidden(*args, **kwargs):
                raise AssertionError("Result-only release Worker cannot rerun graph/model/tool/verification/orchestration")

            runtime = sessions._runtime_service
            runtime.execute_turn = runtime.resume_framework_approval = forbidden
            runtime._deep_agent_bound_runtime_adapter.execute = forbidden
            runtime._deep_agent_bound_runtime_adapter._model_resolver = forbidden
            runtime._tool_runtime_service.record_from_job = forbidden
            sessions._verification_service.build_results = forbidden
            sessions._input_orchestrator_service.orchestrate_async = forbidden
        dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities.from_release(*source_release, deepagents_available=True))
        dispatcher._framework_model_calls = calls
        queue = RedisTaskQueue(settings.database.redis_url,
            stream=settings.orchestration.agent_task_stream if legacy else settings.orchestration.agent_task_v2_stream,
            group="test" if legacy else "prepared-http", client=redis)
        await queue.connect()
        errors = []
        deliveries = []

        async def handle(item):
            deliveries.append({"task_id": item.payload["task_id"], "operation": item.payload["operation"]})
            try:
                handler = dispatcher.handle if legacy else dispatcher.handle_v2
                await handler(item, worker_id="release-context-legacy" if legacy else "release-context-framework")
            except BaseException as exc:
                errors.append(type(exc).__name__)
                raise

        try:
            processed = await RedisTaskWorker(queue, consumer="release-context-worker", handler=handle, block_ms=1,
                reclaim_idle_ms=settings.orchestration.redis_task_reclaim_idle_ms).run_once()
            await redis.set(result_key, json.dumps({"pid": os.getpid(), "processed": processed,
                "errors": errors, "reads": [kind for kind, _ in parts.reads], "deliveries": deliveries,
                "result_only": result_only}))
            assert processed == 1 and not errors
        finally:
            await provider.close()
            await queue.close()
            await resources.close()
            await redis.aclose()

    asyncio.run(run())


def assert_release_native_tool_history(transport, body):
    """Check provider-native pairs and signature blocks after a real governed ToolJob."""
    if transport == "openai_chat_completions":
        calls = [call for item in body["messages"] for call in item.get("tool_calls", [])]
        results = [item for item in body["messages"] if item.get("role") == "tool"]
        call, = calls
        result, = results
        assert call["id"] == result["tool_call_id"] == "native-call"
        name, arguments = call["function"]["name"], json.loads(call["function"]["arguments"])
    elif transport == "openai_responses":
        call, = [item for item in body["input"] if item.get("type") == "function_call"]
        result, = [item for item in body["input"] if item.get("type") == "function_call_output"]
        assert call["call_id"] == result["call_id"] == "native-call"
        name, arguments = call["name"], json.loads(call["arguments"])
    elif transport == "anthropic_messages":
        blocks = [block for item in body["messages"] for block in item.get("content", []) if isinstance(block, dict)]
        call, = [block for block in blocks if block.get("type") == "tool_use"]
        result, = [block for block in blocks if block.get("type") == "tool_result"]
        assert call["id"] == result["tool_use_id"] == "native-call"
        thinking, = [block for block in blocks if block.get("type") == "thinking"]
        assert thinking["signature"] == "fixture-signature" and thinking["thinking"] == "synthetic reasoning"
        name, arguments = call["name"], call["input"]
    else:
        assert transport == "google_gemini_generate_content"
        parts = [part for item in body["contents"] for part in item.get("parts", [])]
        part, = [part for part in parts if "functionCall" in part]
        result, = [part["functionResponse"] for part in parts if "functionResponse" in part]
        call = part["functionCall"]
        assert result["name"] == call["name"]
        assert part["thoughtSignature"] == "Zml4dHVyZS1zaWduYXR1cmU="
        name, arguments = call["name"], call["args"]
    assert name == "inspect_value" and arguments == {"value": "RELEASE_NATIVE_TOOL_INPUT"}
    assert "RELEASE_NATIVE_TOOL_EVIDENCE" in json.dumps(result)
    assert "enterprise_qa_tool_projection" not in json.dumps(body)


async def exercise_release_context_rebuild(h, source_release, directory, config,
        dispatcher, requests, original_body, original_task, original_stage, original_budget, *,
        with_tool_history=False, approval_mode=False, initial_call_count=None):
    import asyncio
    import multiprocessing
    import httpx
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.framework_message_stages import FrameworkMessageStages
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from tests.framework_worker_diagnostics import release_context_worker_process

    original_session = await h.store.get_session(h.session_id)
    transcript = original_session.metadata["framework_transcript_asset"]
    assert transcript["source_turn_id"] == original_task.turn_id and transcript["schema_version"] == 3
    initial_calls = (initial_call_count if initial_call_count is not None
        else 2 if with_tool_history else 1)
    assert len(requests) == initial_calls
    if with_tool_history:
        from src.application.runtime.tool_job_service import ToolJobService
        from src.runtime.postgres_tool_job_store import PostgresToolJobStore

        jobs = ToolJobService(PostgresToolJobStore(h.settings))
        original_jobs = await jobs.list_jobs(h.session_id)
        assert len(original_jobs) == 1
        assert_release_native_tool_history(config.transport, requests[-1]["body"])
    process = None
    framework_queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="prepared-http", client=h.redis)
    await framework_queue.connect()
    try:
        async def consume_in_cold_worker(legacy, label):
            nonlocal process
            result_key = f"{h.prefix}:release-context:{label}"
            process = multiprocessing.get_context("spawn").Process(target=release_context_worker_process,
                args=(h.settings, h.prefix, config, source_release, directory / label, result_key, legacy))
            process.start()
            await asyncio.to_thread(process.join, 90)
            observed = await h.redis.get(result_key)
            assert process.exitcode == 0, {"exitcode": process.exitcode, "result": observed}
            evidence = json.loads(observed or "{}")
            assert evidence["pid"] == process.pid != os.getpid()
            assert evidence["processed"] == 1 and evidence["errors"] == []
            process.close()
            process = None
            return evidence

        # The original public legacy admission feeds an actual StateGraph in
        # its own process, rather than appending synthetic business messages.
        h.app.state.agent_task_dispatcher = h.dispatcher
        legacy_body = {"content": "RELEASE_LEGACY_MIDDLE_INPUT", "model_key": "fake", "mode_key": "default",
            "agent_key": "context-reviewer", "metadata": {"client_message_id": "release-legacy-middle"}}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{h.session_id}/messages", json=legacy_body)
        assert response.status_code == 202, response.text
        legacy_task = await h.tasks.get(response.json()["task"]["id"])
        assert legacy_task.runtime_binding is None
        assert await h.outbox.relay_once(h.queue) == 1
        await consume_in_cold_worker(True, "legacy")
        completed_legacy = await h.tasks.get(legacy_task.id)
        assert completed_legacy.status == "completed", (completed_legacy.status, completed_legacy.error_code)
        assert completed_legacy.worker_id == "release-context-legacy" and completed_legacy.attempt_no == 1
        assert len(requests) == initial_calls + 1
        assert json.dumps(requests[-1]["body"], ensure_ascii=False).count(legacy_body["content"]) == 1
        middle_session = await h.store.get_session(h.session_id)
        assert middle_session.metadata["framework_transcript_asset"] == transcript
        legacy_messages = [message for message in middle_session.messages if message.metadata.get("turn_id") == legacy_task.turn_id]
        assert [message.role.value for message in legacy_messages] == ["user", "assistant"]
        assert [message.content for message in legacy_messages] == [legacy_body["content"], "fixture answer"]

        # The same configured release loader captures a NEW Turn; no historic
        # task/binding is changed to make a newer graph run.
        h.app.state.agent_task_dispatcher = dispatcher
        new_body = {**original_body, "content": "SECOND_COLD_FRAMEWORK_INPUT",
            "metadata": {"client_message_id": "release-cold-next-turn"}}
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{h.session_id}/messages", json=new_body)
        assert response.status_code == 202, response.text
        new_task = await h.tasks.get(response.json()["task"]["id"])
        assert new_task.runtime_binding.release_reference == original_task.runtime_binding.release_reference
        assert new_task.runtime_binding.binding_id != original_task.runtime_binding.binding_id
        assert new_task.runtime_binding.runtime_version == "v2.3.0"
        assert new_task.turn_id != original_task.turn_id
        assert await h.outbox.relay_once(framework_queue) == 1
        evidence = await consume_in_cold_worker(False, "framework")
        assert evidence["reads"] == ["observations", "memory", "cases", "mcp", "settings"]
        new_task = await h.tasks.get(new_task.id)
        assert new_task.status == "completed", (new_task.status, new_task.error_code)
        assert new_task.worker_id == "release-context-framework" and new_task.attempt_no == 1
        assert len(requests) == initial_calls + 2
        wire = json.dumps(requests[-1]["body"], ensure_ascii=False)
        for marker in ("ORIGINAL_CURRENT_INPUT", "RELEASE_LEGACY_MIDDLE_INPUT", "SECOND_COLD_FRAMEWORK_INPUT",
            "FROZEN_SKILL_BODY", "MUTATED_PROJECT_BODY", "OBSERVATION_CONTEXT", "MEMORY_CONTEXT",
            "MCP_CONTEXT", "CASE_CONTEXT", "ATTACHMENT_CONTEXT"):
            assert wire.count(marker) == 1, marker
        assert all(marker not in wire for marker in ("FORGED_PROJECT_BODY", "PRIVATE_PROJECT_AUTHOR", "MUTATED_SKILL_BODY"))
        body = requests[-1]["body"]
        if config.transport == "google_gemini_generate_content":
            history, assistant_role = body["contents"], "model"
        elif config.transport == "openai_responses":
            history, assistant_role = body["input"], "assistant"
        else:
            history, assistant_role = body["messages"], "assistant"
        assert wire.count("fixture answer") == 2
        answers = []
        for item in history:
            if item.get("role") == assistant_role:
                content = item.get("content", item.get("parts", []))
                if content is None:
                    assert config.transport == "openai_chat_completions" and item.get("tool_calls")
                    answers.append("")
                else:
                    answers.append(content if isinstance(content, str) else "".join(
                        part.get("text", "") for part in content if isinstance(part, dict)))
        expected_answers = ["fixture answer", "fixture answer"]
        if approval_mode and config.transport != "openai_responses":
            expected_answers.insert(0, "")
        if with_tool_history:
            if config.transport != "openai_responses":
                expected_answers.insert(0, "")
            assert_release_native_tool_history(config.transport, body)
            assert await jobs.list_jobs(h.session_id) == original_jobs
        assert answers == expected_answers
        stage = FrameworkMessageStages(h.tasks).get(new_task.id, h.session_id)
        assert stage.phase == "projected"
        graph = parse_graph_input_asset(stage.source_manifest["graph_input_asset"])
        prepared = graph.runtime_preparation.initial_state["context_bundle"]["framework_transcript_preparation"]
        expected_ids = [message.id for message in middle_session.messages
            if message.role.value in {"user", "assistant", "system"}] + [new_task.user_message_id]
        assert prepared["covered_message_ids"] == expected_ids
        assert prepared["source_input_message_id"] == new_task.user_message_id
        assert set(prepared["business_message_map"]) == set(expected_ids)
        if with_tool_history:
            display, = [message for message in middle_session.messages if message.role.value == "tool"]
            assert display.metadata["context_eligible"] is False
            assert display.id not in prepared["covered_message_ids"]
            assert display == next(message for message in original_session.messages if message.id == display.id)
        assert graph.framework_messages[:len(transcript["framework_messages"])] == transcript["framework_messages"]
        budget = await h.calls.snapshot(new_task.runtime_binding)
        assert budget.policy.schema_version == 3 and budget.reserved_calls == 1 and budget.actual_tokens == 10
        assert budget.calls[0].phase == "completed"
        assert await h.calls.snapshot(original_task.runtime_binding) == original_budget
        assert FrameworkMessageStages(h.tasks).get(original_task.id, h.session_id) == original_stage
        assert (await h.tasks.get(original_task.id)) == original_task
        final = await h.store.get_session(h.session_id)
        assert final.messages[:-2] == middle_session.messages
        assert [message.content for message in final.messages[-2:]] == ["SECOND_COLD_FRAMEWORK_INPUT", "fixture answer"]
        assert final.messages[-2].id == new_task.user_message_id
        assert final.metadata["framework_transcript_asset"]["source_turn_id"] == new_task.turn_id
    finally:
        h.app.state.agent_task_dispatcher = dispatcher
        if process is not None and process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 10)
        await framework_queue.close()


def assert_release_approval_wire(transport, body, *, expect_result=False):
    """Verify both native siblings remain paired while approval is partial."""
    if transport == "openai_chat_completions":
        calls = [call for item in body["messages"] for call in item.get("tool_calls", [])]
        results = [item for item in body["messages"] if item.get("role") == "tool"]
        if expect_result:
            assert {call["id"] for call in calls} >= {"native-call-A", "native-call-B"}
            assert {item["tool_call_id"] for item in results} == {"native-call-B"}
        else:
            assert body.get("tools") and not results
    elif transport == "openai_responses":
        calls = [item for item in body["input"] if item.get("type") == "function_call"]
        results = [item for item in body["input"] if item.get("type") == "function_call_output"]
        if expect_result:
            assert {call["call_id"] for call in calls} >= {"native-call-A", "native-call-B"}
            assert {item["call_id"] for item in results} == {"native-call-B"}
        else:
            assert body.get("tools") and not results
    elif transport == "anthropic_messages":
        blocks = [block for item in body["messages"] for block in item.get("content", []) if isinstance(block, dict)]
        calls = [block for block in blocks if block.get("type") == "tool_use"]
        results = [block for block in blocks if block.get("type") == "tool_result"]
        if expect_result:
            assert {call["id"] for call in calls} >= {"native-call-A", "native-call-B"}
            assert {item["tool_use_id"] for item in results} == {"native-call-B"}
        else:
            assert body.get("tools") and not results
        if expect_result:
            assert any(block.get("type") == "thinking" and block.get("signature") == "fixture-signature"
                for block in blocks)
    else:
        assert transport == "google_gemini_generate_content"
        parts = [part for item in body["contents"] for part in item.get("parts", [])]
        calls = [part["functionCall"] for part in parts if "functionCall" in part]
        results = [part["functionResponse"] for part in parts if "functionResponse" in part]
        if expect_result:
            assert {call.get("id") for call in calls} >= {"native-call-A", "native-call-B"}
            assert {item["name"] for item in results} == {"inspect_value"}
        else:
            assert body.get("tools") and not results
        if expect_result:
            assert any(part.get("thoughtSignature") == "Zml4dHVyZS1zaWduYXR1cmU=" for part in parts)
    assert "enterprise_qa_tool_projection" not in json.dumps(body)


async def exercise_release_approval_rebuild(h, source_release, directory, config, dispatcher, requests,
        original_body, original_task, original_stage, original_budget, project, *, initial_call_count=1,
        hard_kill=False, kill_point="before_execution"):
    """Run mixed sibling decisions through the public route and cold v2 Workers."""
    import asyncio
    import multiprocessing
    import httpx
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.framework_message_stages import FrameworkMessageStages
    from tests.framework_worker_diagnostics import release_context_worker_process
    from tests.test_framework_chat_models import _reply

    def decision_receipt(approval_id):
        from src.infrastructure.postgres_runtime import postgres_connect
        from src.runtime.framework_approval_journal import FrameworkApprovalJournal

        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            return FrameworkApprovalJournal(h.settings).get_receipt_in_transaction(cur, approval_id)

    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="prepared-http", client=h.redis)
    await queue.connect()
    release_capabilities = FrameworkWorkerCapabilities.from_release(*source_release, deepagents_available=True)
    process = None
    recovery_terminals = []

    async def run_cold(task, label, *, pause_key=None, expected_status="completed", reclaim=False, result_only=False):
        nonlocal process
        result_key = f"{h.prefix}:release-approval:{label}"
        worker_settings = h.settings.model_copy(deep=True)
        if pause_key is not None:
            worker_settings.orchestration.resource_default_lease_seconds = 2
        if reclaim:
            worker_settings.orchestration.redis_task_reclaim_idle_ms = 1
        process = multiprocessing.get_context("spawn").Process(target=release_context_worker_process,
            args=(worker_settings, h.prefix, config, source_release, directory / label, result_key, False, True,
                pause_key, kill_point, result_only))
        process.start()
        if pause_key is not None:
            async with asyncio.timeout(90):
                while True:
                    observed = await h.redis.get(f"{pause_key}:entered")
                    if observed:
                        gate = json.loads(observed)
                        assert gate == {"pid": process.pid, "task_id": task.id, "kill_point": kill_point}
                        assert process.pid != os.getpid() and process.is_alive()
                        break
                    assert process.exitcode is None, {"exitcode": process.exitcode}
                    await asyncio.sleep(.05)
            process.terminate()
            await asyncio.to_thread(process.join, 15)
            assert process.exitcode is not None and process.exitcode != 0
            process.close()
            process = None
            return None
        await asyncio.to_thread(process.join, 120)
        observed = await h.redis.get(result_key)
        assert process.exitcode == 0, {"exitcode": process.exitcode, "result": observed}
        evidence = json.loads(observed or "{}")
        assert evidence["pid"] == process.pid != os.getpid()
        assert evidence["processed"] == 1 and evidence["errors"] == []
        assert evidence["result_only"] is result_only
        assert evidence["deliveries"] == [{"task_id": task.id, "operation": task.operation}]
        process.close()
        process = None
        current = await h.tasks.get(task.id)
        assert current.status == expected_status, (current.status, current.error_code)
        assert current.worker_id == "release-context-framework"
        return current

    async def consume(task, label):
        terminal_gap = kill_point == "before_asset"
        if hard_kill and label == ("approval-a" if terminal_gap else "approval-b"):
            await run_cold(task, label, pause_key=f"{h.prefix}:approval-hard-kill")
            from tests.test_framework_graph_input_asset import reap_naturally_expired_native_resources

            await reap_naturally_expired_native_resources(h)
            running = await h.tasks.get(task.id, framework_capabilities=release_capabilities)
            assert running.status == "running" and running.attempt_no == 1
            before_jobs = await h.sessions._runtime_service._tool_job_service.list_jobs(h.session_id)
            before_receipt = decision_receipt(task.reference_id)
            assert before_receipt is not None
            assert (before_receipt.applied_at is None) is (not terminal_gap)
            if terminal_gap:
                assert sorted(job.status.value for job in before_jobs) == ["completed", "denied"]
                assert before_receipt.state == "delivered" and before_receipt.applied_at is not None
                assert await h.redis.llen(f"{h.prefix}:release-approval-effects") == 1
                gap_stage = FrameworkMessageStages(h.tasks).get(original_task.id, h.session_id)
                assert gap_stage.phase == "runtime_submitted"
                assert "runtime_result_asset" not in gap_stage.source_manifest
                gap_session = await h.store.get_session(h.session_id)
                assert gap_session.metadata.get("framework_transcript_asset") is None
                oracle = json.loads(await h.redis.get(f"{h.prefix}:release-approval-result-oracle"))
                gap_budget = await h.calls.snapshot(task.runtime_binding)
                assert gap_budget.reserved_calls == 2 and all(call.phase == "completed" for call in gap_budget.calls)
            elif kill_point == "before_execution":
                assert all(job.status.value == "waiting_approval" and job.started_at is None for job in before_jobs)
                assert before_receipt.state == "queued"
                assert await h.redis.llen(f"{h.prefix}:release-approval-effects") == 0
            else:
                assert kill_point == "unknown_effect"
                assert sorted(job.status.value for job in before_jobs) == ["running", "waiting_approval"]
                assert await h.redis.llen(f"{h.prefix}:release-approval-effects") == 1
            assert running.lease_token and await h.store.renew_turn_execution(h.session_id, running.lease_token, 0)
            expired = await h.tasks.claim(task.id, worker_id="release-expiry-observer", expected_binding=running.runtime_binding,
                framework_capabilities=release_capabilities)
            assert expired.status == "recovery_required" and expired.error_code == "execution_owner_expired"
            assert expired.attempt_id == running.attempt_id and expired.attempt_no == 1
            recovery_terminals.append(await h.tasks.get(task.id))
            assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 1
            assert await run_cold(task, "expired-origin-delivery", expected_status="recovery_required",
                reclaim=True) == recovery_terminals[0]
            assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 0
            recoveries = [item for item in await h.tasks.list_session(h.session_id)
                if item.operation == "framework_reconcile"]
            recovery, = recoveries
            assert recovery.parent_task_id == task.id and recovery.runtime_binding == task.runtime_binding
            assert await h.outbox.relay_once(queue) == 1
            recovered = await run_cold(recovery, "reconciliation",
                expected_status="recovery_required" if kill_point == "unknown_effect" else "completed",
                result_only=terminal_gap)
            assert await h.tasks.get(task.id) == recovery_terminals[0]
            assert len(requests) == (2 if terminal_gap else 1)
            assert await h.calls.snapshot(task.runtime_binding) == (gap_budget if terminal_gap else original_budget)
            if kill_point == "unknown_effect":
                assert recovered.result_payload is None and recovered.error_code == "FrameworkApprovalRecoveryRequired"
                assert await h.sessions._runtime_service._tool_job_service.list_jobs(h.session_id) == before_jobs
                assert decision_receipt(task.reference_id) == before_receipt
                assert not [item for item in await h.tasks.list_session(h.session_id) if item.operation == "approval_recover"]
                assert await h.tasks.ensure_framework_reconciliation(recovered.id) is None
                assert await h.outbox.relay_once(queue) == 0
                from tests.test_framework_approval_recovery import outbox

                terminal_tasks = await h.tasks.list_session(h.session_id)
                await queue.enqueue(outbox(h, recovered.id)["payload"])
                assert await run_cold(recovered, "unknown-terminal-replay", expected_status="recovery_required") == recovered
                assert await h.tasks.list_session(h.session_id) == terminal_tasks
                assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 0
                assert await h.redis.llen(f"{h.prefix}:release-approval-effects") == 1
                assert decision_receipt(task.reference_id) == before_receipt
                assert await h.tasks.get(task.id) == recovery_terminals[0]
                return recovered
            assert recovered.result_payload and recovered.result_status == "reconciled"
            assert await h.sessions._runtime_service._tool_job_service.list_jobs(h.session_id) == before_jobs
            successor = await h.tasks.get(recovered.result_payload["successor_task_id"])
            assert successor.operation == "approval_recover" and successor.parent_task_id == recovered.id
            assert successor.runtime_binding == task.runtime_binding and successor.reference_id == task.reference_id
            if terminal_gap:
                assert recovered.result_payload["proof"]["scope"] == "application_finalization"
                assert successor.input["recovery_proof"]["scope"] == "application_finalization"
                sealed = FrameworkMessageStages(h.tasks).get(original_task.id, h.session_id)
                raw = sealed.source_manifest["runtime_result_asset"]
                assert raw["runtime_result"] == oracle["runtime_result"]
                assert raw["verification_results"] == oracle["verification_results"]
                assert raw["task_id"] == task.id and raw["attempt_id"] == expired.attempt_id
                assert decision_receipt(task.reference_id) == before_receipt
            assert await h.outbox.relay_once(queue) == 1
            await run_cold(successor, f"{label}-replacement", result_only=terminal_gap)
            if terminal_gap:
                assert len(requests) == 2 and await h.calls.snapshot(task.runtime_binding) == gap_budget
                assert await h.sessions._runtime_service._tool_job_service.list_jobs(h.session_id) == before_jobs
                assert decision_receipt(task.reference_id) == before_receipt
            assert await h.tasks.get(task.id) == recovery_terminals[0]
            return await h.tasks.get(successor.id)
        return await run_cold(task, label)

    try:
        session = await h.store.get_session(h.session_id)
        assert session.status.value == "waiting_approval"
        assert session.metadata.get("framework_transcript_asset") is None
        approvals = await h.store.list_approvals(h.session_id)
        by_call = {item.metadata.get("call_id"): item for item in approvals}
        assert set(by_call) >= {"native-call-A", "native-call-B"}
        assert len(requests) == initial_call_count == 1
        assert_release_approval_wire(config.transport, requests[0]["body"])

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{h.session_id}/approvals/{by_call['native-call-B'].id}",
                json={"decision": "approved", "reason": "approve B"})
        assert response.status_code == 202, response.text
        b_task = await h.tasks.get(response.json()["task"]["id"])
        assert b_task.runtime_binding == original_task.runtime_binding
        assert await h.outbox.relay_once(queue) == 1
        await consume(b_task, "approval-b")
        if hard_kill and kill_point == "unknown_effect":
            unknown = await h.store.get_session(h.session_id)
            assert unknown.metadata.get("framework_transcript_asset") is None
            assert unknown.metadata["pending_turn"]["turn_id"] == original_task.turn_id
            assert len(requests) == 1 and await h.calls.snapshot(original_task.runtime_binding) == original_budget
            approvals = await h.store.list_approvals(h.session_id)
            assert next(item for item in approvals if item.id == by_call["native-call-A"].id).status.value == "pending"
            return
        after_b = await h.store.get_session(h.session_id)
        assert after_b.status.value == "waiting_approval"
        approvals = await h.store.list_approvals(h.session_id)
        assert next(item for item in approvals if item.id == by_call["native-call-A"].id).status.value == "pending"
        assert next(item for item in approvals if item.id == by_call["native-call-B"].id).status.value == "approved"
        assert len(requests) == 1
        jobs = await h.sessions._runtime_service._tool_job_service.list_jobs(h.session_id)
        assert len(jobs) == 2
        approved_job = next(job for job in jobs if job.input_payload == {"value": "RELEASE_APPROVAL_B"})
        pending_job = next(job for job in jobs if job.id != approved_job.id)
        assert approved_job.status.value == "completed" and approved_job.attempt == 1
        assert pending_job.status.value == "waiting_approval" and pending_job.started_at is None
        assert after_b.metadata.get("framework_transcript_asset") is None
        effects = [json.loads(item) for item in await h.redis.lrange(f"{h.prefix}:release-approval-effects", 0, -1)]
        assert len(effects) == 1 and effects[0]["job_id"] == approved_job.id
        assert effects[0]["arguments"] == {"value": "RELEASE_APPROVAL_B"}
        applied_b = decision_receipt(b_task.reference_id)
        assert applied_b.applied_at is not None

        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
            response = await client.post(f"/sessions/{h.session_id}/approvals/{by_call['native-call-A'].id}",
                json={"decision": "denied", "reason": "deny A"})
        assert response.status_code == 202, response.text
        a_task = await h.tasks.get(response.json()["task"]["id"])
        assert a_task.runtime_binding == original_task.runtime_binding
        assert await h.outbox.relay_once(queue) == 1
        await consume(a_task, "approval-a")
        final = await h.store.get_session(h.session_id)
        assert final.status.value == "completed"
        asset = final.metadata.get("framework_transcript_asset")
        assert asset and asset["source_turn_id"] == original_task.turn_id
        assert len(requests) == 2
        jobs = await h.sessions._runtime_service._tool_job_service.list_jobs(h.session_id)
        assert sorted(job.status.value for job in jobs) == ["completed", "denied"]
        assert all(job.attempt == 1 and job.started_at is not None for job in jobs if job.status.value == "completed")
        assert all(job.started_at is None for job in jobs if job.status.value == "denied")
        stage = FrameworkMessageStages(h.tasks).get(original_task.id, h.session_id)
        assert stage.phase == "projected"
        from langchain_core.messages import AIMessage, ToolMessage, messages_to_dict
        from src.schemas.runtime_binding import RuntimeCheckpointSource
        from src.schemas.framework_graph_input import parse_graph_input_asset

        graph_input = parse_graph_input_asset(stage.source_manifest["graph_input_asset"])
        from src.infrastructure.postgres_runtime import postgres_connect
        from src.runtime.postgres_runtime_owner import runtime_owner_table
        with postgres_connect(h.settings) as connection, connection.cursor() as cur:
            cur.execute(f"SELECT binding_id,session_id,turn_id,thread_id,runtime_binding,owner_epoch,task_id,attempt_id,worker_id "
                f"FROM {runtime_owner_table(h.settings)} WHERE binding_id=%s", (original_task.runtime_binding.binding_id,))
            owner_row = cur.fetchone()
        assert owner_row is not None
        source = RuntimeCheckpointSource(binding=original_task.runtime_binding,
            owner_epoch=owner_row["owner_epoch"], task_id=owner_row["task_id"],
            attempt_id=owner_row["attempt_id"], worker_id=owner_row["worker_id"])
        adapter = h.sessions._runtime_service._deep_agent_bound_runtime_adapter
        async with adapter.open_native_reader(graph_input, source=source) as (agent, saver):
            terminal = await agent.aget_state({"configurable": {"thread_id": original_task.runtime_binding.thread_id}})
        native = terminal.values["messages"]
        calls = [call for message in native if isinstance(message, AIMessage) for call in message.tool_calls]
        results = [message for message in native if isinstance(message, ToolMessage)]
        assert [call["id"] for call in calls] == ["native-call-A", "native-call-B"]
        assert sorted(message.tool_call_id for message in results) == ["native-call-A", "native-call-B"]
        assert not terminal.next and not terminal.tasks and not terminal.interrupts
        assert messages_to_dict(native) == asset["framework_messages"]
        budget = await h.calls.snapshot(original_task.runtime_binding)
        assert budget.reserved_calls == 2 and all(call.phase == "completed" for call in budget.calls)
        assert original_stage is not None
        await exercise_release_context_rebuild(h, source_release, directory, config, dispatcher, requests,
            original_body, original_task, stage, budget, with_tool_history=False, approval_mode=True,
            initial_call_count=2)
        assert await h.sessions._runtime_service._tool_job_service.list_jobs(h.session_id) == jobs
        assert decision_receipt(b_task.reference_id) == applied_b
        assert [json.loads(item) for item in await h.redis.lrange(f"{h.prefix}:release-approval-effects", 0, -1)] == effects
        for previous in recovery_terminals:
            assert await h.tasks.get(previous.id) == previous
        if hard_kill:
            assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 0
    finally:
        if process is not None and process.is_alive():
            process.terminate()
            await asyncio.to_thread(process.join, 10)
        await queue.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("preparation,selection,transport", [
    pytest.param(preparation, selection, "openai_chat_completions", id=f"{preparation}-{selection}")
    for preparation in ("captured", "external", "external_v3")
    for selection in ("explicit", "auto", "session_preference")
] + [pytest.param("external_v3_rebuild", "explicit", "openai_chat_completions", id="external_v3_rebuild-explicit")]
  + [pytest.param("external_v3_rebuild", "explicit", transport, id=f"external_v3_rebuild-{transport}")
    for transport in ("openai_responses", "anthropic_messages", "google_gemini_generate_content")]
  + [pytest.param("external_v3_tools_rebuild", "explicit", transport, id=f"external_v3_tools_rebuild-{transport}")
    for transport in ("openai_chat_completions", "openai_responses", "anthropic_messages", "google_gemini_generate_content")]
  + [pytest.param("external_v3_approval_rebuild", "explicit", transport, id=f"external_v3_approval_rebuild-{transport}")
    for transport in ("openai_chat_completions", "openai_responses", "anthropic_messages", "google_gemini_generate_content")]
  + [pytest.param("external_v3_approval_hard_kill", "explicit", transport,
        id=f"external_v3_approval_hard_kill-{transport}")
    for transport in ("openai_chat_completions", "openai_responses", "anthropic_messages", "google_gemini_generate_content")]
  + [pytest.param("external_v3_approval_unknown_kill", "explicit", transport,
        id=f"external_v3_approval_unknown_kill-{transport}")
    for transport in ("openai_chat_completions", "openai_responses", "anthropic_messages", "google_gemini_generate_content")]
  + [pytest.param("external_v3_approval_asset_gap", "explicit", transport,
        id=f"external_v3_approval_asset_gap-{transport}")
    for transport in ("openai_chat_completions", "openai_responses", "anthropic_messages", "google_gemini_generate_content")])
async def test_http_prepared_release_runs_full_context_graph_and_commits_original_assets(admission,
        isolate_recovery_stores, current_source_release, tmp_path, monkeypatch, selection, preparation, transport, formal_project):
    import httpx
    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from src.application.models.model_runtime_service import ModelRuntimeService
    from src.application.runtime.tool_job_service import ToolJobService
    from src.infrastructure.redis_task_queue import QueuedTask, RedisTaskQueue
    from src.runtime.framework_message_stages import FrameworkMessageStages
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore
    from src.runtime.redis_task_worker import RedisTaskWorker
    from src.schemas.framework_graph_input import parse_graph_input_asset
    from src.schemas.project import ProjectUpdateRequest
    from tests.test_agent_task_dispatch import payload
    from tests.test_framework_chat_models import _config, _provider

    h = admission
    external = preparation != "captured"
    with_tool_history = preparation == "external_v3_tools_rebuild"
    approval_mode = preparation.startswith("external_v3_approval_")
    hard_kill = preparation in {"external_v3_approval_hard_kill", "external_v3_approval_unknown_kill",
        "external_v3_approval_asset_gap"}
    kill_point = {"external_v3_approval_unknown_kill": "unknown_effect",
        "external_v3_approval_asset_gap": "before_asset"}.get(preparation, "before_execution")
    cross_turn = preparation.endswith("_rebuild") or approval_mode
    expected_model_calls = 2 if with_tool_history else 1
    reservation_version = 2 if preparation.startswith("external_v3") else 1
    h.settings.database.postgres_tool_artifact_table = h.prefix + "_artifacts"
    projects, project = formal_project.service, formal_project.project
    h.sessions._project_service = projects
    job_store = PostgresToolJobStore(h.settings)
    jobs = ToolJobService(job_store)
    provider = DeepAgentCheckpointProvider(h.settings)
    parts = full_context_components(tmp_path, projects)
    if with_tool_history:
        descriptor = parts.tool_registry.get("inspect_value").model_copy(update={
            "permission_level": "safe", "category": "knowledge"})
        parts.tool_registry.register_dynamic(descriptor, "inspect_value")
    effects = []
    frozen_inputs = []
    original_record = FrameworkMessageStages.record_graph_input

    async def record(stages, owner, asset, *, submission_source=None):
        result = await original_record(stages, owner, asset, submission_source=submission_source)
        frozen_inputs.append(parse_graph_input_asset(asset))
        # The actual model request must use the already assembled original,
        # not reopen mutable Skills/projects after its graph-input was saved.
        parts.skill_file.write_text("# Changed Skill\nMUTATED_SKILL_BODY", encoding="utf-8")
        await projects.update(project.id, ProjectUpdateRequest(description="MUTATED_PROJECT_BODY"))
        return result

    monkeypatch.setattr(FrameworkMessageStages, "record_graph_input", record)
    try:
        await job_store.initialize()
        original_project = project.model_dump(mode="json", exclude={"created_by"})
        session = await h.store.get_session(h.session_id)
        session.project_id = project.id
        await h.store.save_session(session)
        reply_index = 0

        def next_reply(_body):
            nonlocal reply_index
            from tests.test_framework_chat_models import _reply, _tool_reply

            reply = (_tool_reply(transport, tool_calls=[
                    ("native-call-A", "inspect_value", {"value": "RELEASE_APPROVAL_A"}),
                    ("native-call-B", "inspect_value", {"value": "RELEASE_APPROVAL_B"}),
                ]) if approval_mode and reply_index == 0 else
                _tool_reply(transport, name="inspect_value", arguments={"value": "RELEASE_NATIVE_TOOL_INPUT"})
                if with_tool_history and reply_index == 0 else _reply(transport))
            identity = f"release-context-{reply_index}"
            if transport == "google_gemini_generate_content":
                reply["responseId"] = identity
            else:
                reply["id"] = identity
            if transport == "openai_responses":
                for index, item in enumerate(reply["output"]):
                    item["id"] = f"{identity}-message-{index}"
            reply_index += 1
            return reply

        with _provider(transport, response_factory=next_reply if cross_turn else None) as (url, requests):
            config = _config(transport, url, key="fake", is_active=True)
            replacement = _config(transport, url, key="new-default", is_active=True)
            reads = []

            class Registry:
                def get_runtime_config(self, key):
                    reads.append(key)
                    if key == config.key:
                        return config
                    if key == replacement.key:
                        return replacement
                    raise KeyError(key)

                def get_default_runtime_config(self):
                    reads.append("default")
                    return replacement

            active_configurations = [config]
            external_registry = None
            configuration_reads = []
            if external:
                from threading import Event
                from src.infrastructure.model_config_store import MySQLModelConfigStore
                from src.registry.models import ModelRegistry
                from tests.test_framework_submission_loading import require_unlocked_session

                model_store = MySQLModelConfigStore(h.settings)
                material_loading = Event()

                def list_active():
                    # The admission read must not own this row. Runtime reads
                    # coexist with legitimate Session heartbeat transactions.
                    if material_loading.is_set():
                        require_unlocked_session(h)
                        configuration_reads.append("admission")
                    else:
                        configuration_reads.append("runtime")
                    return list(active_configurations)

                monkeypatch.setattr(model_store, "list_active", list_active)
                external_registry = ModelRegistry(model_store)
                original_get = external_registry.get_runtime_config
                original_default = external_registry.get_default_runtime_config

                def get_model(key):
                    reads.append(key)
                    return original_get(key)

                def get_default():
                    reads.append("default")
                    return original_default()

                monkeypatch.setattr(external_registry, "get_runtime_config", get_model)
                monkeypatch.setattr(external_registry, "get_default_runtime_config", get_default)
                parts.model_registry = external_registry
            models = ModelRuntimeService(external_registry or Registry(), h.settings)
            h.sessions._runtime_service = full_context_runtime(h.settings, parts, models, jobs, provider, h.calls, h.store)
            if with_tool_history or approval_mode:
                async def inspect(arguments, context):
                    effects.append((arguments, context.tool_job_id))
                    return {"status": "completed",
                        "summary": ("RELEASE_NATIVE_TOOL_EVIDENCE" if with_tool_history
                            else "RELEASE_APPROVAL_TOOL_EVIDENCE"), "value": arguments["value"]}

                h.sessions._runtime_service._tool_runtime_service._handlers["inspect_value"] = inspect
            prepared = []
            captured = (prepare_submission(current_source_release, root_model_key="fake",
                model_configurations={"fake": config}) if preparation == "captured" else None)

            def prepare(session, request, command):
                selected = bind_captured_submission(captured, session_id=session.id, turn_id=command.turn_id,
                    binding_id="full-" + command.task_id, created_at=command.created_at)
                prepared.append(selected)
                return selected

            if external:
                from src.application.orchestration.framework_submission_service import FrameworkReleaseSubmissionLoader
                from src.core.config import DeepAgentsConfig

                reference_path = tmp_path / "configured-release-reference.json"
                reference_path.write_text(current_source_release[1].model_dump_json(), encoding="utf-8")
                h.settings.deep_agents = DeepAgentsConfig(**{**h.settings.deep_agents.model_dump(),
                    "enabled": True, "checkpoint_enabled": True, "release_store": current_source_release[0],
                    "release_reference": reference_path, "message_submission_policy": {
                        "checkpoint_namespace": "prepared:v2", "max_calls": 8, "max_tokens": 100_000,
                        "deadline_seconds": 300, "graph_input_reservation_version": reservation_version}})
                capabilities = FrameworkWorkerCapabilities.from_configuration(h.settings.deep_agents)
                source_loader = FrameworkReleaseSubmissionLoader.from_configuration(h.settings.deep_agents, capabilities,
                    agent_registry=parts.agent_registry, model_registry=external_registry)

                async def load(session, request, command):
                    material_loading.set()
                    try:
                        value = await source_loader(session, request, command)
                        prepared.append(value)
                        return value
                    finally:
                        material_loading.clear()

                dispatcher = prepared_dispatcher(h, current_source_release, None, loader=load)
            else:
                dispatcher = prepared_dispatcher(h, current_source_release, prepare)
            requested_key = "auto" if selection == "auto" else "fake" if selection == "explicit" else None
            if selection == "session_preference":
                session = await h.store.get_session(h.session_id)
                session.preferred_model = config.key
                await h.store.save_session(session)
            body = payload("ORIGINAL_CURRENT_INPUT", key="full-context-http", model_key=requested_key, mode_key="code_review",
                agent_key="context-reviewer", skill_keys=["tdd-review"], context={"requested_tool_keys": ["inspect_value"],
                    "project_id": "foreign-project", "project_context": {"description": "FORGED_PROJECT_BODY"}},
                attachments=[{"name": "context.txt", "text_excerpt": "ATTACHMENT_CONTEXT"}]).model_dump(mode="json")
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
                response = await client.post(f"/sessions/{h.session_id}/messages", json=body)
            assert response.status_code == 202 and requests == []
            task_id = response.json()["task"]["id"]
            if external:
                assert configuration_reads and set(configuration_reads) == {"admission"}
                assert not material_loading.is_set()
                # A runtime config read does not participate in PG admission.
                # A legitimate concurrent heartbeat may own this row; prove
                # our config-store fixture does not add a runtime lock probe.
                with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                    cur.execute(f"SELECT id FROM {h.settings.database.postgres_session_table} WHERE id=%s FOR UPDATE",
                        (h.session_id,))
                    assert external_registry.get_runtime_config(config.key).key == config.key
                assert configuration_reads[-1] == "runtime"
            active_configurations[:] = [replacement, config]
            if selection == "session_preference":
                session = await h.store.get_session(h.session_id)
                session.preferred_model = replacement.key
                await h.store.save_session(session)
            queue = RedisTaskQueue(h.settings.database.redis_url,
                stream=h.settings.orchestration.agent_task_v2_stream, group="prepared-http", client=h.redis)
            await queue.connect()
            assert await h.outbox.relay_once(queue_for_stream=lambda stream: queue if stream == queue.stream else None) == 1
            errors = []

            async def handle(item):
                try:
                    await dispatcher.handle_v2(item, worker_id="full-context-http-worker")
                except Exception as exc:
                    errors.append(exc)
                    raise

            worker = RedisTaskWorker(queue, consumer="full-context-http-worker", handler=handle, block_ms=0)
            assert await worker.run_once() == 1
            if errors:
                raise errors[0]
            task = await h.tasks.get(task_id)
            if approval_mode:
                initial_stage = FrameworkMessageStages(h.tasks).get(task_id, h.session_id)
                initial_budget = await h.calls.snapshot(prepared[0].binding)
                await exercise_release_approval_rebuild(h, current_source_release, tmp_path, config,
                    dispatcher, requests, body, task, initial_stage, initial_budget, project,
                    initial_call_count=1, hard_kill=hard_kill, kill_point=kill_point)
                return
            assert task.status == "completed" and task.runtime_binding == prepared[0].binding
            assert len(requests) == expected_model_calls
            assert len(frozen_inputs) == len(prepared) == 1
            graph = frozen_inputs[0]
            assert graph.runtime_preparation.identity.binding == task.runtime_binding
            assert graph.model_key == "fake" and graph.runtime_preparation.initial_state["selected_model_key"] == "fake"
            assert graph.context["project_id"] == project.id
            assert graph.context["project_context"] == original_project
            assert graph.runtime_preparation.initial_state["context_bundle"]["project_context"] == original_project
            assert (await projects.get(project.id)).description == "MUTATED_PROJECT_BODY"
            assert "default" not in reads and replacement.key not in reads and "auto" not in reads
            stage = FrameworkMessageStages(h.tasks).get(task_id, h.session_id)
            assert stage.phase == "projected"
            assert parse_graph_input_asset(stage.source_manifest["graph_input_asset"]) == graph
            assert stage.execution_request["model_key"] == "fake"
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT input_payload FROM {h.settings.database.postgres_agent_task_table} WHERE id=%s", (task_id,))
                assert cur.fetchone()["input_payload"] == body
            snapshot = await h.calls.snapshot(task.runtime_binding)
            assert snapshot.policy == prepared[0].model_budget and snapshot.actual_tokens == 10 * expected_model_calls
            assert snapshot.policy.schema_version == {1: 2, 2: 3}[reservation_version]
            assert snapshot.policy.graph_input_reservation_version == reservation_version
            assert snapshot.reserved_calls == expected_model_calls
            assert all(call.phase == "completed" for call in snapshot.calls)
            wire = json.dumps(requests[0]["body"], ensure_ascii=False)
            for marker in ("FROZEN_SKILL_BODY", "OBSERVATION_CONTEXT", "MEMORY_CONTEXT", "MCP_CONTEXT", "CASE_CONTEXT",
                "ATTACHMENT_CONTEXT", "ORIGINAL_CURRENT_INPUT", "FROZEN_PROJECT_BODY"):
                assert wire.count(marker) == 1, marker
            assert "MUTATED_SKILL_BODY" not in wire and "code review pilot" not in wire
            assert all(marker not in wire for marker in (
                "MUTATED_PROJECT_BODY", "FORGED_PROJECT_BODY", "PRIVATE_PROJECT_AUTHOR"))
            assert [kind for kind, _ in parts.reads] == ["observations", "memory", "cases", "mcp", "settings"]
            assert next(args for kind, args in parts.reads if kind == "cases")["project_id"] == project.id
            session = await h.store.get_session(h.session_id)
            if with_tool_history:
                job, = await jobs.list_jobs(h.session_id)
                assert job.status == "completed" and job.attempt == 1
                assert job.input_payload == {"value": "RELEASE_NATIVE_TOOL_INPUT"}
                assert job.output_payload["summary"] == "RELEASE_NATIVE_TOOL_EVIDENCE"
                assert effects == [({"value": "RELEASE_NATIVE_TOOL_INPUT"}, job.id)]
                assert sorted(message.role.value for message in session.messages) == ["assistant", "tool", "user"]
                by_role = {message.role.value: message for message in session.messages}
                assert by_role["user"].id == task.user_message_id
                assert by_role["tool"].metadata["tool_call_id"] == job.call_id
                assert by_role["tool"].metadata["context_eligible"] is False
                assert "RELEASE_NATIVE_TOOL_EVIDENCE" in by_role["tool"].content
                assert [by_role["user"].content, by_role["assistant"].content] == ["ORIGINAL_CURRENT_INPUT", "fixture answer"]
                from src.infrastructure.storage_utils import ensure_utc_datetime

                result = stage.source_manifest["runtime_result_asset"]
                assert by_role["assistant"].id == result["assistant_message_id"]
                assert ensure_utc_datetime(by_role["assistant"].created_at) == ensure_utc_datetime(result["projection_at"])
                assert ensure_utc_datetime(by_role["tool"].created_at) == ensure_utc_datetime(job.completed_at)
            else:
                assert [message.content for message in session.messages] == ["ORIGINAL_CURRENT_INPUT", "fixture answer"]
            # Duplicate delivery may only ACK the existing committed result.
            with postgres_connect(h.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT payload FROM {h.settings.database.postgres_task_outbox_table}")
                command_wire = cur.fetchone()["payload"]
            await dispatcher.handle_v2(QueuedTask("duplicate-prepared", command_wire), worker_id="duplicate")
            assert len(requests) == expected_model_calls and await h.calls.snapshot(task.runtime_binding) == snapshot
            if cross_turn:
                await exercise_release_context_rebuild(h, current_source_release, tmp_path, config,
                    dispatcher, requests, body, task, stage, snapshot, with_tool_history=with_tool_history)
                if with_tool_history:
                    assert effects == [({"value": "RELEASE_NATIVE_TOOL_INPUT"}, job.id)]
    finally:
        await provider.close()
        with postgres_connect(h.settings) as conn, conn.cursor() as cur:
            cur.execute(f"DROP SCHEMA IF EXISTS {h.settings.deep_agents.checkpoint_schema} CASCADE")
            cur.execute(f"DROP TABLE IF EXISTS {h.settings.database.postgres_tool_artifact_table}")
            cur.execute(f"DROP TABLE IF EXISTS {h.settings.database.postgres_tool_job_table}")


@pytest.fixture
def isolate_recovery_stores(admission):
    # Same explicit isolation as the recovery harness, but not autouse: pure
    # source/codec tests must not silently require a database or be skipped.
    admission.settings.orchestration.agent_task_v2_stream = admission.prefix + ":message-recovery"
    admission.settings.deep_agents.checkpoint_schema = admission.prefix + "_checkpoints"
    admission.settings.database.postgres_tool_job_table = admission.prefix + "_jobs"


def test_binding_freezes_a_release_reference_and_fingerprint():
    original = binding()
    selected = binding(release_reference=REFERENCE)
    assert selected.fingerprint != original.fingerprint
    assert selected.model_dump(mode="json")["release_reference"] == REFERENCE
    assert RuntimeBinding.model_validate(selected.model_dump(mode="json")) == selected
    assert "release_reference" not in original.model_dump(mode="json")
    changed = selected.model_dump(mode="json")
    changed["release_reference"]["source_revision"] = "d" * 40
    with pytest.raises(ValueError, match="fingerprint"):
        RuntimeBinding.model_validate(changed)


def test_lock_and_runtime_version_alone_cannot_claim_a_release_pinned_binding():
    selected = binding(release_reference=REFERENCE)
    capabilities = FrameworkWorkerCapabilities("a" * 64, True)
    with pytest.raises(TaskDeferred, match="framework_release_artifact_unavailable"):
        capabilities.require(selected, operation="message")


@pytest.mark.parametrize("field,value", [("archive_sha256", "d" * 64), ("size_bytes", 5678),
    ("source_revision", "e" * 40)])
def test_worker_requires_the_complete_release_reference_not_only_the_digest(field, value):
    selected = binding(release_reference=REFERENCE)
    reference = FrameworkReleaseReference.model_validate(REFERENCE)
    capabilities = FrameworkWorkerCapabilities("a" * 64, True, release_reference=reference)
    capabilities.require(selected, operation="message")
    changed = FrameworkReleaseReference.model_validate({**REFERENCE, field: value})
    with pytest.raises(TaskDeferred, match="framework_release_artifact_unavailable"):
        replace(capabilities, release_reference=changed).require(selected, operation="message")
    # Unpinned historical contracts remain readable; no automatic association.
    capabilities.require(binding(), operation="message")


@pytest.mark.parametrize("version", [True, "1", 1.0, None, 2])
def test_nested_release_version_is_strict_and_cannot_use_model_copy_to_skip_validation(version):
    with pytest.raises(ValueError):
        binding(release_reference={**REFERENCE, "schema_version": version})
    forged = FrameworkReleaseReference.model_validate(REFERENCE).model_copy(update={"schema_version": version})
    with pytest.raises(ValueError):
        binding(release_reference=forged)


def test_future_reference_version_is_deferred_by_the_existing_command_reader():
    wire = command(binding(release_reference=REFERENCE)).model_dump(mode="json")
    wire["runtime_binding"]["release_reference"]["schema_version"] = 2
    with pytest.raises(TaskDeferred, match="framework_command_format_unavailable"):
        FrameworkWorkerCapabilities.require_command_format(wire)


def test_restored_source_can_be_checked_against_its_release_without_git(tmp_path, release):
    from src.runtime.framework_release_archive import require_installed_release, restore_release

    store, reference = release
    destination = tmp_path / "installed"
    restore_release(store, reference, destination)
    checked = require_installed_release(destination, store, reference)
    assert checked.source_revision == reference.source_revision
    assert not (destination / ".git").exists()


@pytest.mark.parametrize("change", ["modified", "missing", "extra"])
def test_installation_rejects_source_drift_before_importing_it(tmp_path, release, monkeypatch, change):
    from src.runtime import framework_release_archive as module

    store, reference = release
    destination = tmp_path / "installed"
    module.restore_release(store, reference, destination)
    path = destination / "Agent_Server/src/runtime/framework_worker_capabilities.py"
    if change == "modified":
        path.write_bytes(path.read_bytes() + b"\n# drift\n")
    elif change == "missing":
        path.unlink()
    else:
        (path.parent / "unarchived.py").write_bytes(b"# unarchived executable source")

    def unexpected_import(*args):
        pytest.fail("Source drift must be rejected before the import probe")

    monkeypatch.setattr(module, "_probe", unexpected_import)
    with pytest.raises(ValueError, match="Installed release source"):
        module.require_installed_release(destination, store, reference)


def test_installation_accepts_utf8_bom_and_windows_checkout_newlines(tmp_path, release):
    from src.runtime.framework_release_archive import require_installed_release, restore_release

    store, reference = release
    destination = tmp_path / "installed"
    restore_release(store, reference, destination)
    path = destination / "Agent_Server/src/runtime/framework_worker_capabilities.py"
    text = path.read_text(encoding="utf-8-sig")
    path.write_bytes(b"\xef\xbb\xbf" + text.replace("\n", "\r\n").encode("utf-8"))
    (destination / "Agent_Server/.env").write_bytes(b"SYNTHETIC_UNUSED_PRIVATE_DATA=not-a-real-secret")
    assert require_installed_release(destination, store, reference).source_revision == reference.source_revision


@pytest.mark.parametrize("section", ["environment", "formats", "tools"])
def test_installation_rechecks_the_active_environment_and_definitions(tmp_path, release, monkeypatch, section):
    from src.runtime import framework_release_archive as module

    store, reference = release
    destination = tmp_path / "installed"
    module.restore_release(store, reference, destination)
    original = module._probe

    def changed(source):
        actual = original(source)
        actual[section]["synthetic_drift"] = "different"
        return actual

    monkeypatch.setattr(module, "_probe", changed)
    with pytest.raises(ValueError, match="environment or definitions"):
        module.require_installed_release(destination, store, reference)


def test_capability_factory_cannot_advertise_a_reference_before_installation_check(monkeypatch, tmp_path):
    from src.runtime import framework_release_archive as module

    checked = []

    def verify(project, store, reference):
        checked.append((project, store, reference))

    monkeypatch.setattr(module, "require_installed_release", verify)
    reference = FrameworkReleaseReference.model_validate(REFERENCE)
    caps = FrameworkWorkerCapabilities.from_release(tmp_path, reference, deepagents_available=True)
    assert checked == [(Path(module.__file__).resolve().parents[3], tmp_path, reference)]
    assert caps.release_reference == reference and caps.deepagents_available

    def denied(*args):
        raise ValueError("synthetic installation mismatch")

    monkeypatch.setattr(module, "require_installed_release", denied)
    with pytest.raises(ValueError, match="installation mismatch"):
        FrameworkWorkerCapabilities.from_release(tmp_path, reference, deepagents_available=True)


def test_previous_committed_reader_preserves_old_wire_and_defers_new_reference(tmp_path):
    from src.runtime.framework_release_archive import archive_release, restore_release

    # HEAD advances to the new reader after its commit. A historical contract
    # must keep using the actual old implementation, not whichever HEAD is now.
    store = tmp_path / "previous-store"
    reference = archive_release(Path(__file__).resolve().parents[2], store,
        revision="b6646d89c83bd4cc9e45fc2b8bdca4499a407039")
    destination = tmp_path / "previous-release"
    restore_release(store, reference, destination)
    messages = [command(binding()).model_dump(mode="json"),
        command(binding(release_reference=REFERENCE)).model_dump(mode="json")]
    path = tmp_path / "commands.json"
    path.write_text(json.dumps(messages), encoding="utf-8")
    probe = '''
import json, pathlib, sys
root = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root / 'Agent_Server'))
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.task_deferred import TaskDeferred
old, pinned = json.loads(pathlib.Path(sys.argv[2]).read_text(encoding='utf-8'))
loaded = FrameworkWorkerCapabilities.require_command_format(old)
assert loaded.model_dump(mode='json') == old
try:
    FrameworkWorkerCapabilities.require_command_format(pinned)
except TaskDeferred as exc:
    assert str(exc) == 'framework_command_format_unavailable'
else:
    raise AssertionError('Previous reader must defer an unknown binding field')
print('previous_reader_old_wire_unchanged_new_reference_deferred')
'''
    result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(destination), str(path)],
        cwd=destination, capture_output=True, timeout=30)
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)
    assert b"old_wire_unchanged_new_reference_deferred" in result.stdout


@pytest.fixture(scope="module")
def current_source_release(tmp_path_factory):
    from src.runtime import framework_release_archive as module

    tmp_path = tmp_path_factory.mktemp("current-source-release")
    checkout = Path(__file__).resolve().parents[2]
    snapshot = tmp_path / "trusted-source-snapshot"
    snapshot.mkdir()
    names = set(module.METADATA)
    names.update(name for name in module.OPTIONAL_METADATA if (checkout / name).is_file())
    names.update(path.relative_to(checkout).as_posix() for path in (checkout / "Agent_Server/src").rglob("*")
        if path.is_file() and module._source_name(path.relative_to(checkout).as_posix()))
    for name in names:
        destination = snapshot / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes((checkout / name).read_bytes())
    # The capability identity hashes raw lock bytes. Preserve this test's
    # actual installed lock even under a host-wide core.autocrlf setting;
    # only the isolated fixture repository gets these attributes.
    (snapshot / ".gitattributes").write_text("uv.lock -text\nrequirements.lock -text\n", encoding="utf-8")
    # This is an isolated test commit of the current implementation, not a
    # published commit in the user's repository or an independent venv install.
    environment = {**os.environ, "GIT_AUTHOR_NAME": "Release Test", "GIT_COMMITTER_NAME": "Release Test",
        "GIT_AUTHOR_EMAIL": "release@example.invalid", "GIT_COMMITTER_EMAIL": "release@example.invalid"}
    for args in (("init",), ("add", "."), ("commit", "-m", "trusted current source snapshot")):
        subprocess.run(["git", *args], cwd=snapshot, env=environment, capture_output=True, check=True, timeout=120)
    store = tmp_path / "snapshot-store"
    reference = module.archive_release(snapshot, store)
    return store, reference


def test_current_source_release_archives_the_actual_stage_material_schemas(tmp_path, current_source_release):
    import zipfile
    from src.runtime import framework_message_stages
    from src.runtime.framework_release_archive import require_installed_release, restore_release

    store, reference = current_source_release
    with zipfile.ZipFile(store / (reference.archive_sha256 + ".zip")) as archive:
        formats = json.loads(archive.read("release/formats.json"))
    assert formats["message_stage_materials"] == framework_message_stages.message_stage_material_schemas()
    from src.schemas.framework_approval import FrameworkApprovalEffectAdjudication, FrameworkApprovalEffectObservation
    assert formats["FrameworkApprovalEffectAdjudication"] == FrameworkApprovalEffectAdjudication.model_json_schema()
    assert formats["FrameworkApprovalEffectObservation"] == FrameworkApprovalEffectObservation.model_json_schema()
    from src.schemas.framework_message_stage import FrameworkApprovalPausedSettlementProof, FrameworkApprovalPausedFinalizationProof

    assert formats["FrameworkApprovalPausedSettlementProof"] == FrameworkApprovalPausedSettlementProof.model_json_schema()
    assert formats["FrameworkApprovalPausedFinalizationProof"] == FrameworkApprovalPausedFinalizationProof.model_json_schema()
    destination = tmp_path / "installed-with-material-inventory"
    restore_release(store, reference, destination)
    assert require_installed_release(destination, store, reference).source_revision == reference.source_revision


@pytest.mark.parametrize("change", ["missing", "changed"])
def test_installation_rejects_self_consistent_but_stale_material_definitions(tmp_path, current_source_release, change):
    import hashlib
    from src.runtime import framework_release_archive as module
    from tests.test_framework_release_archive import rewrite_release

    def alter(files):
        formats = json.loads(files["release/formats.json"])
        if change == "missing":
            del formats["message_stage_materials"]["runtime_result_asset"]
        else:
            formats["message_stage_materials"]["runtime_result_asset"]["properties"]["schema_version"]["const"] = 99
        content = module._json(formats)
        files["release/formats.json"] = content
        manifest = json.loads(files[module.MANIFEST])
        manifest["files"]["release/formats.json"] = {
            "sha256": hashlib.sha256(content).hexdigest(), "size_bytes": len(content)}
        files[module.MANIFEST] = module._json(manifest)

    store, reference = rewrite_release(tmp_path, current_source_release, alter)
    # Byte integrity is not proof that definitions match the installed readers.
    module.verify_release(store, reference)
    destination = tmp_path / "installed-with-stale-inventory"
    module.restore_release(store, reference, destination)
    with pytest.raises(ValueError, match="environment or definitions"):
        module.require_installed_release(destination, store, reference)


def test_previous_source_without_material_inventory_keeps_its_original_release_definitions(tmp_path):
    import zipfile
    from src.runtime.framework_release_archive import archive_release, require_installed_release, restore_release

    # Freeze the implementation before the catalogue export. Do not treat a
    # future HEAD as an old reader or add definitions to an existing object.
    store = tmp_path / "previous-material-store"
    reference = archive_release(Path(__file__).resolve().parents[2], store,
        revision="908c11ba9d2f089f0d860c9c9634464176c5ee0d")
    path = store / (reference.archive_sha256 + ".zip")
    original = path.read_bytes()
    with zipfile.ZipFile(path) as archive:
        assert "message_stage_materials" not in json.loads(archive.read("release/formats.json"))
    destination = tmp_path / "installed-before-material-inventory"
    restore_release(store, reference, destination)
    assert require_installed_release(destination, store, reference).source_revision == reference.source_revision
    assert path.read_bytes() == original


def test_current_source_snapshot_resolves_a_pinned_binding_in_a_fresh_process(tmp_path, current_source_release):
    from src.runtime import framework_release_archive as module

    store, reference = current_source_release
    restored = tmp_path / "restored-current-source"
    manifest = module.restore_release(store, reference, restored)
    selected = binding(release_reference=reference,
        dependency_lock_sha256=manifest.environment["worker_capabilities"]["dependency_lock_sha256"])
    path = tmp_path / "pinned-binding.json"
    path.write_text(selected.model_dump_json(), encoding="utf-8")
    probe = '''
import json, pathlib, sys
root = pathlib.Path(sys.argv[1]).resolve()
sys.path.insert(0, str(root / 'Agent_Server'))
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
from src.runtime.framework_release_archive import verify_release
from src.schemas.runtime_binding import RuntimeBinding
binding = RuntimeBinding.model_validate_json(pathlib.Path(sys.argv[3]).read_bytes())
caps = FrameworkWorkerCapabilities.from_release(pathlib.Path(sys.argv[2]), binding.release_reference, deepagents_available=True)
caps.require(binding, operation='message')
manifest = verify_release(pathlib.Path(sys.argv[2]), binding.release_reference)
loaded = [pathlib.Path(item.__file__).resolve() for name, item in sys.modules.items()
    if name.startswith('src.') and getattr(item, '__file__', None)]
assert loaded and all(path.is_relative_to(root) for path in loaded)
assert {'src.runtime.framework_worker_capabilities', 'src.runtime.framework_release_archive',
    'src.schemas.runtime_binding', 'src.schemas.framework_release'} <= set(sys.modules)
assert caps.release_reference.source_revision == manifest.source_revision
print(json.dumps({'reference_verified': True, 'inside_restored_source': True, 'modules': len(loaded)}))
'''
    result = subprocess.run([sys.executable, "-I", "-B", "-c", probe, str(restored), str(store), str(path)],
        cwd=restored, capture_output=True, check=True, timeout=120)
    observed = json.loads(result.stdout)
    assert observed["reference_verified"] and observed["inside_restored_source"] and observed["modules"] > 0


@pytest.mark.asyncio
async def test_direct_pinned_claim_cannot_bypass_release_capabilities(admission, isolate_recovery_stores):
    h = admission
    assert h.settings.deep_agents.checkpoint_schema == h.prefix + "_checkpoints"
    h.binding = RuntimeBinding.model_validate({**h.binding.model_dump(mode="json", exclude={"fingerprint"}),
        "release_reference": REFERENCE})
    h.command = h.command.model_copy(update={"runtime_binding": h.binding})
    task = await submit(h)
    before = database_state(h)
    with pytest.raises(TaskDeferred, match="framework_release_artifact_unavailable"):
        await h.tasks.claim(task.id, worker_id="unverified-release", expected_binding=h.binding)
    assert database_state(h) == before and h.runtime.calls == []


def pin(h):
    assert h.settings.deep_agents.checkpoint_schema == h.prefix + "_checkpoints"
    h.binding = RuntimeBinding.model_validate({**h.binding.model_dump(mode="json", exclude={"fingerprint"}),
        "release_reference": REFERENCE})
    h.command = h.command.model_copy(update={"runtime_binding": h.binding})
    return FrameworkWorkerCapabilities("a" * 64, True,
        release_reference=FrameworkReleaseReference.model_validate(REFERENCE))


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["queued", "claimed", "running", "cancelled"])
async def test_release_mismatch_defers_inside_claim_before_any_transition(admission, isolate_recovery_stores, status, caplog):
    h = admission
    matching = pin(h)
    task = await submit(h)
    if status != "queued":
        original = await h.tasks.claim(task.id, worker_id="release-origin", expected_binding=h.binding,
            framework_capabilities=matching)
        if status == "running":
            await h.tasks.begin(original, resource_id="release-fixture", fencing_token=1)
        if status == "cancelled":
            await h.tasks.finish(original, status="cancelled", error_code="synthetic_release_cancelled")
        else:
            assert await h.store.renew_turn_execution(h.session_id, original.lease_token, 0)
    before = database_state(h)
    with pytest.raises(TaskDeferred, match="framework_release_artifact_unavailable"):
        await h.tasks.claim(task.id, worker_id="different-release", expected_binding=h.binding,
            framework_capabilities=replace(matching, release_reference=None))
    assert database_state(h) == before and h.runtime.calls == []
    records = [row for row in caplog.records if row.message == "framework_release_reader_unavailable"]
    assert len(records) == 1 and records[0].task_id == task.id
    assert records[0].binding_id == h.binding.binding_id and records[0].worker_id == "different-release"
    assert records[0].reason == "framework_release_artifact_unavailable" and records[0].exc_info is None


@pytest.mark.asyncio
async def test_release_mismatch_keeps_the_same_real_redis_delivery(admission, isolate_recovery_stores):
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.redis_task_worker import RedisTaskWorker

    h = admission
    pin(h)
    await submit(h)
    selected = dispatcher(h)
    queue = RedisTaskQueue(h.settings.database.redis_url,
        stream=h.settings.orchestration.agent_task_v2_stream, group="release-reference")
    await queue.connect()

    async def handle(item):
        await selected.handle_v2(item, worker_id="unverified-release")

    try:
        assert await h.outbox.relay_once(queue_for_stream=lambda stream: queue if stream == queue.stream else None) == 1
        before, entries = database_state(h), await h.redis.xrange(queue.stream)
        assert await RedisTaskWorker(queue, consumer="unverified-release", handler=handle,
            block_ms=1, max_retries=0).run_once() == 0
        assert database_state(h) == before and h.executions == h.runtime.calls == []
        assert (await h.redis.xpending(queue.stream, queue.group))["pending"] == 1
        assert await h.redis.xrange(queue.stream) == entries and await h.redis.xlen(queue.stream + ":dead_letter") == 0
        pending = await queue.consume(consumer="unverified-release", stream_id="0", block_ms=0)
        assert len(pending) == 1 and pending[0].retry_count == 0
        assert pending[0].message_id == entries[0][0] and pending[0].payload == h.command.model_dump(mode="json")
    finally:
        await queue.close()


@pytest.mark.asyncio
async def test_matching_reference_is_persisted_once_and_reaches_original_dispatcher(admission, isolate_recovery_stores):
    from src.runtime.postgres_agent_task_store import AgentSubmissionConflict

    h = admission
    matching = pin(h)
    first = await submit(h)
    before = database_state(h)
    assert (await submit(h)).id == first.id and database_state(h) == before
    loaded = await h.tasks.get(first.id)
    assert loaded.runtime_binding == h.binding
    assert loaded.runtime_binding.release_reference == matching.release_reference
    changed = RuntimeBinding.model_validate({**h.binding.model_dump(mode="json", exclude={"fingerprint"}),
        "release_reference": {**REFERENCE, "archive_sha256": "d" * 64}})
    with pytest.raises(AgentSubmissionConflict, match="binding"):
        await h.tasks.submit_v2(h.command.model_copy(update={"runtime_binding": changed}),
            h.payload, h.message, idempotency_key=h.key, model_budget=h.budget)
    assert database_state(h) == before
    selected = dispatcher(h, matching)
    await deliver(h, selected)
    assert h.executions == [first.id] and h.claimed_epochs == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("store,reference", [(None, "reference.json"), ("store", None)])
async def test_cli_requires_both_release_arguments_before_service_start(monkeypatch, store, reference):
    from src.cli import run_agent_v2_worker as cli

    def unexpected_settings():
        pytest.fail("Invalid CLI options must fail before settings or service startup")

    monkeypatch.setattr(cli, "get_settings", unexpected_settings)
    with pytest.raises(ValueError, match="Both release"):
        await cli._run(once=True, worker_id="invalid-options",
            release_store=Path(store) if store else None, release_reference=Path(reference) if reference else None)


@pytest.mark.asyncio
async def test_cli_rejects_unverified_release_before_lifespan_or_queue(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from src.cli import run_agent_v2_worker as cli

    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(
        deep_agents=SimpleNamespace(enabled=True, checkpoint_enabled=True)))
    path = tmp_path / "reference.json"
    path.write_text(json.dumps(REFERENCE), encoding="utf-8")

    def reject(*args, **kwargs):
        raise ValueError("synthetic unverified release")

    def unexpected(*args, **kwargs):
        pytest.fail("Unverified release must not start lifespan or queue")

    monkeypatch.setattr(FrameworkWorkerCapabilities, "from_release", reject)
    monkeypatch.setattr(cli, "app", SimpleNamespace(router=SimpleNamespace(lifespan_context=unexpected)))
    monkeypatch.setattr(cli, "RedisTaskQueue", unexpected)
    with pytest.raises(ValueError, match="unverified release"):
        await cli._run(once=True, worker_id="unverified-release", release_store=tmp_path, release_reference=path)
