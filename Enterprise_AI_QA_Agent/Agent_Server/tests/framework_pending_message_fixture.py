"""Nonapproval original wait, known before owner loss; no external provider."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from src.application.deep_agents.result_projection import DeepAgentRuntimeError
from src.application.models.framework_model_call_policy import FrameworkModelCallPolicy, model_config_fingerprint
from src.application.models.model_runtime_service import ModelRuntimeService
from src.runtime.execution_context import framework_owner_scope
from src.runtime.framework_message_stages import FrameworkMessageStages, message_source_manifest
from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
from src.runtime.session_event_sink import SessionEventSink
from src.schemas.framework_graph_input import FrameworkProjectionIdentity
from src.schemas.framework_model_call import FrameworkModelBudget
from src.schemas.runtime_binding import RuntimeCheckpointSource
from src.schemas.session import ExecutionRequest, SendMessageRequest, SessionStatus
from src.schemas.tool_job import ToolJobStatus
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_runtime import root_budget_provider, build_runtime
from tests.test_framework_approval_recovery import expire
from tests.test_framework_chat_models import _config
from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload

@pytest_asyncio.fixture
async def ordinary_pending_message(request, projection_harness, root_budget_provider, monkeypatch):
    h = projection_harness
    artifact_mode = getattr(request, 'param', None)
    inline_artifact = artifact_mode == 'inline_artifact'
    rustfs_artifact = artifact_mode in {'rustfs_artifact', 'rustfs_live_artifact'}
    transport, (url, requests) = root_budget_provider
    config = _config(transport, url, key='fake')
    fingerprint = model_config_fingerprint(config)
    await h.tasks.finish(h.owner, status='completed', result_status='completed')
    session = await h.store.get_session(h.session_id)
    session.status = SessionStatus.idle
    repeated_summary = artifact_mode == 'archived_repeat_summary'
    if repeated_summary:
        from tests.test_framework_context_transcript import message as history_message
        from tests.test_framework_model_policy import force_summary

        force_summary(monkeypatch)
        previous = uuid4().hex
        session.messages.extend([
            history_message(uuid4().hex, 'user', 'Earlier review', previous),
            history_message(uuid4().hex, 'assistant', 'Earlier answer', previous),
        ])
    await h.store.save_session(session)
    binding_options = {'model_config_fingerprint': fingerprint}
    if artifact_mode in {'archived_reader', 'archived_pause', 'archived_repeat_summary'}:
        from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities

        binding_options['dependency_lock_sha256'] = FrameworkWorkerCapabilities.from_artifact(
            deepagents_available=True).dependency_lock_sha256
    h.binding = make_binding(h.session_id, 'ordinary-wait-' + uuid4().hex, **binding_options)
    calls = PostgresFrameworkModelCalls(h.settings)
    await calls.initialize()
    h.tables.extend([calls.budgets_table, calls.calls_table, calls.uploads_table])
    budget = FrameworkModelBudget(max_calls=8, max_tokens=500_000,
        deadline_at=datetime.now(timezone.utc) + timedelta(minutes=10), model_config_fingerprints={'fake': fingerprint})
    payload = make_payload().model_copy(update={'content': 'Inspect A/B', 'model_key': 'fake',
        'context': {'requested_tool_keys': ['inspect_value']}})
    # This fixture enters Runtime directly after stage preparation. Match
    # SessionService's delivered current-input metadata instead of excluding
    # the only user message (which leaves Gemini with no contents).
    message = make_message(h, h.binding).model_copy(update={'content': 'Inspect A/B',
        'metadata': {'turn_id': h.binding.turn_id, 'context_eligible': True, 'delivery_status': 'delivered'}})
    submitted = await h.tasks.submit_v2(make_command(h, h.binding), payload,
        message, idempotency_key=uuid4().hex, model_budget=budget)
    h.owner = await h.tasks.claim(submitted.id, worker_id='ordinary-wait', expected_binding=h.binding)
    await h.tasks.begin(h.owner, resource_id='ordinary-wait', fencing_token=3)
    h.effects = []
    descriptor = h.registry.get('inspect_value').model_copy(update={'permission_level': 'safe'})
    h.registry.register_dynamic(descriptor, 'inspect_value')
    policy = FrameworkModelCallPolicy(calls=calls, model_config_resolver=lambda key: config)
    build_runtime(h, model_call_policy=policy)
    models = ModelRuntimeService(SimpleNamespace(get_runtime_config=lambda key: config), h.settings)
    h.runtime._model_runtime_service = models
    adapter = h.runtime._deep_agent_bound_runtime_adapter
    adapter._model_resolver = models.resolve_langchain_chat_model
    if rustfs_artifact:
        from src.application.artifacts.artifact_storage_service import ArtifactStorageService

        service = ArtifactStorageService(h.settings)
        if artifact_mode == 'rustfs_artifact':
            class ObjectBody:
                def __init__(self, content):
                    self.content = content
                    self.position = 0

                def read(self, size=-1):
                    if size < 0:
                        size = len(self.content) - self.position
                    chunk = self.content[self.position:self.position + size]
                    self.position += len(chunk)
                    return chunk

                def close(self):
                    pass

            class ObjectClient:
                def __init__(self):
                    self.buckets = {'qa-agent'}
                    self.objects = {}

                def head_bucket(self, *, Bucket):
                    assert Bucket in self.buckets

                def put_object(self, *, Bucket, Key, Body, ContentType):
                    self.objects[(Bucket, Key)] = (Body, ContentType)

                def get_object(self, *, Bucket, Key):
                    content, content_type = self.objects[(Bucket, Key)]
                    return {'Body': ObjectBody(content), 'ContentType': content_type,
                        'ContentLength': len(content), 'ETag': '"pending-fixture"'}

                def close(self):
                    pass

            h.pending_rustfs_client = ObjectClient()
            service._rustfs_client = lambda: h.pending_rustfs_client
        else:
            client = service._rustfs_client()
            client.head_bucket(Bucket=h.settings.storage.rustfs_bucket)
            h.pending_rustfs_client = client
        h.runtime._tool_runtime_service._artifact_storage_service = service

    async def waiting(arguments, context):
        h.effects.append((arguments['value'], context.tool_job_id))
        if arguments['value'] == 'B':
            return {'status': 'waiting_resource', 'waiting_reason': 'browser_lease_lost'}
        result = {'status': 'completed', 'summary': 'original A result', 'value': 'A'}
        if inline_artifact or rustfs_artifact:
            artifact = {'type': 'text', 'label': 'evidence.txt',
                'content': 'original attachment bytes', 'source_tag': 'pending-fixture'}
            if rustfs_artifact:
                artifact['filename'] = 'evidence.txt'
            result['artifacts'] = [artifact]
        return result
    h.runtime._tool_runtime_service._handlers['inspect_value'] = waiting
    session = await h.store.get_session(h.session_id)
    request = ExecutionRequest(session_id=h.session_id, turn_id=h.binding.turn_id, trace_id=h.owner.trace_id,
        user_message='Inspect A/B', normalized_input='Inspect A/B', mode_key='default', agent_key='coordinator',
        model_key='fake', runtime_binding=h.binding, context={'requested_tool_keys': ['inspect_value']})
    stages = FrameworkMessageStages(h.tasks)
    await stages.begin(h.owner.runtime_owner, message_source_manifest(session, h.binding,
        SendMessageRequest.model_validate(h.owner.input), modes=h.sessions._mode_registry.list()))
    await stages.freeze_execution(h.owner.runtime_owner, request)
    await stages.submit_runtime(h.owner.runtime_owner)
    identity = FrameworkProjectionIdentity(binding=h.binding, assistant_message_id='ordinary-wait-assistant',
        snapshot_id='ordinary-wait-snapshot', snapshot_version=1, snapshot_created_at=datetime(2026, 10, 28))
    sink = SessionEventSink(h.store, h.session_id, capacity=1, fence={}, runtime_owner=h.owner.runtime_owner)
    with framework_owner_scope(h.owner.runtime_owner), pytest.raises(DeepAgentRuntimeError) as original_failure:
        await sink.run(h.runtime.execute_turn, session, request, projection_identity=identity,
            on_graph_input=lambda raw: stages.record_graph_input(h.owner.runtime_owner, raw))
    expected_purposes = ['summary', 'agent'] if repeated_summary else ['agent']
    assert len(requests) == len(expected_purposes) and sorted(value for value, _ in h.effects) == ['A', 'B'], (
        len(requests), sorted(value for value, _ in h.effects), str(original_failure.value))
    jobs = {job.input_payload['value']: job for job in await h.jobs.list_jobs(h.session_id) if job.turn_id == h.binding.turn_id}
    assert jobs['A'].status == ToolJobStatus.completed and jobs['B'].status == ToolJobStatus.waiting_resource
    ledger = await calls.snapshot(h.binding)
    assert ledger.reserved_calls == len(expected_purposes) and all(call.phase == 'completed' for call in ledger.calls)
    assert [call.intent.purpose for call in ledger.calls] == expected_purposes
    if repeated_summary:
        assert 'Earlier review' in requests[0]['body']['messages'][0]['content']
        assert [bool(row['body'].get('tools')) for row in requests] == [False, True]
    # Trusted original-domain terminal arrives while its original owner is valid.
    with framework_owner_scope(h.owner.runtime_owner):
        closed = await h.jobs.mark_completed(jobs['B'].id, summary='original B terminal', output_payload={})
    assert closed.status == ToolJobStatus.completed and closed.started_at == jobs['B'].started_at
    h.pending_source = RuntimeCheckpointSource(**{key: getattr(h.owner.runtime_owner, key)
        for key in RuntimeCheckpointSource.model_fields})
    h.pending_graph_input = stages.get(h.owner.id, h.session_id).source_manifest['graph_input_asset']
    h.pending_stages, h.calls = stages, calls
    h.pending_requests = requests
    h.pending_original_effects = list(h.effects)
    h.pending_original_jobs = [job.model_dump(mode='json') for job in await h.jobs.list_jobs(h.session_id)]
    if artifact_mode in {'pause_before_expiry', 'archived_pause'}:
        h.settings.deep_agents.pause_requests_enabled = True
        assert await h.tasks.pause(h.session_id, reason='hold after tool settlement')
    h.expired = await expire(h, h.owner)
    yield h
