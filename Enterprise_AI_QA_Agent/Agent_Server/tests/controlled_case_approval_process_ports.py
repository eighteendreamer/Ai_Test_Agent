"""Disposable test composition of the original approval Dispatcher, not a scheduler."""
import asyncio
from contextlib import AsyncExitStack
from dataclasses import replace
import json
from types import SimpleNamespace


def approval_worker(settings_data, config_data, prefix, raw, gate, mode, *, business_port=None,
        settlement_recovery=False, capabilities_factory=None):
    from redis import Redis as SyncRedis
    from redis.asyncio import Redis
    from src.core.config import Settings
    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from src.application.models.framework_model_call_policy import FrameworkModelCallPolicy
    from src.application.models.model_runtime_service import ModelRuntimeService
    from src.application.runtime.controlled_case_adapter import ControlledCaseGraphAdapter
    from src.application.runtime.controlled_case_executor import ControlledCaseExecutor
    from src.application.runtime.controlled_case_runtime import ControlledCaseRuntime
    from src.application.runtime.tool_job_service import ToolJobService
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.runtime.controlled_case_approval_continuation import ControlledCaseApprovalContinuations
    from src.runtime.controlled_case_approval_repark import ControlledCaseApprovalReparks
    from src.runtime.controlled_case_approval_submission import ControlledCaseApprovalSubmission
    from src.runtime.controlled_case_approval_wait import ControlledCaseApprovalWaits
    from src.runtime.controlled_case_assessment import ControlledCaseAssessments
    from src.runtime.controlled_case_settlement import ControlledCaseSettlements
    from src.runtime.framework_approval_projection import FrameworkApprovalProjection
    from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore
    from src.runtime.redis_task_worker import RedisTaskWorker
    from src.runtime.resource_lease_manager import RedisResourceLeaseManager
    from src.schemas.model_config import ModelConfigRecord
    from src.schemas.runtime_binding import RuntimeExecutionOwner
    from tests.test_agent_task_dispatch import build_services, Runtime
    from tests.test_controlled_case_approval_dispatch import dispatch_caps
    from tests.test_controlled_case_graph import business_bridge
    from tests.controlled_case_recovery_process_ports import prohibit_read_writes

    async def work():
        windows = {'after_claim', 'before_progress', 'progress_transaction', 'progress_reply',
            'repark_transaction', 'repark_reply', 'before_redis_ack'}
        producing = mode in windows or mode == 'finish'
        if not producing and mode not in {'read', 'read_incompatible'}:
            raise ValueError('Unknown isolated approval producer window')
        settings = Settings.model_validate(settings_data)
        redis = Redis.from_url(settings.database.redis_url, decode_responses=True, socket_timeout=65)
        resources = RedisResourceLeaseManager(settings.database.redis_url, client=redis,
            key_prefix=prefix, cleanup_stream=prefix + ':cleanup')
        await resources.connect()
        store, tasks, sessions, dispatcher = build_services(settings, Runtime(), resources)
        provider = None
        async with AsyncExitStack() as stack:
            try:
                caps = capabilities_factory(dispatch_caps()) if capabilities_factory is not None else dispatch_caps()
                recovery_flags = ("controlled_case_available", "controlled_case_approval_expiry_observation_available",
                    "controlled_case_settlement_admission_available", "controlled_case_settlement_available",
                    "controlled_case_approval_settlement_recovery_available")
                if settlement_recovery:
                    assert producing, "Recovery probe requires the complete original execution composition"
                    caps = replace(caps, **{name: True for name in recovery_flags})
                def forbidden(*args, **kwargs):
                    with SyncRedis.from_url(settings.database.redis_url, socket_timeout=65) as sync:
                        sync.incr(prefix + ':approval-producer-forbidden')
                    raise AssertionError('ACK-only approval Worker tried to execute or acquire authority')
                task = await tasks.get(raw['task_id'])
                executor = None
                if producing:
                    model = ModelConfigRecord.model_validate(config_data)
                    models = ModelRuntimeService(SimpleNamespace(get_runtime_config=lambda key: model), settings)
                    provider = DeepAgentCheckpointProvider(settings)
                    adapter = ControlledCaseGraphAdapter(model_resolver=models.resolve_langchain_chat_model,
                        checkpointer_factory=provider.open, model_call_policy=FrameworkModelCallPolicy(
                            calls=PostgresFrameworkModelCalls(settings), model_config_resolver=models.get_model_config))
                    h = SimpleNamespace(settings=settings, models=models, store=store, session_id=task.session_id,
                        binding=task.runtime_binding, task=task)
                    root_task = await tasks.get(task.input['controlled_case_approval_admission']['origin_task_id'])
                    original = caps.require_case_input_format(root_task.input['case_execution_input'])
                    if business_port is None:
                        bridge = await stack.enter_async_context(business_bridge(h, [], approval_required=True, table_names=(
                            settings.database.postgres_tool_job_table, settings.database.postgres_tool_artifact_table)))
                        expected = {step.item.key: step.item.instructions if step.item.kind == 'prepare' else step.content_json
                            for step in original.context.steps}
                        async def effect(arguments, context):
                            await redis.rpush(prefix + ':approval-producer-effects', json.dumps(dict(
                                arguments=arguments, call_id=context.call_id, job_id=context.tool_job_id)))
                            if mode != 'finish':
                                await redis.rpush(gate + ':tool_entered', 'running')
                                assert await redis.blpop(gate + ':tool_release', timeout=60), 'Approval tool gate timed out'
                            return {'status': 'completed', 'summary': 'local fixture only, not a real target',
                                'expectations': expected, 'artifacts': [{'type': 'text', 'label': 'fixture evidence',
                                    'content': 'original local approval evidence'}]}
                        bridge.runtime._tool_runtime_service._handlers['inspect_source'] = effect
                    else:
                        h.provider, h.policy, h.calls = provider, adapter._model_call_policy, PostgresFrameworkModelCalls(settings)
                        bridge = await stack.enter_async_context(business_port(h, original, model.key))
                    runtime_service, projection = bridge.runtime, bridge.projection
                else:
                    assert config_data is None
                    runtime_service = SimpleNamespace()
                    projection = FrameworkApprovalProjection(settings, sessions=store,
                        jobs=ToolJobService(PostgresToolJobStore(settings)))
                    caps = replace(caps, controlled_case_available=False,
                        controlled_case_approval_state_available=False, controlled_case_approval_result_available=False,
                        controlled_case_approval_finalization_available=False, controlled_case_approval_assessment_available=False,
                        controlled_case_approval_settlement_available=False, controlled_case_approval_claim_available=False,
                        controlled_case_approval_delivery_available=False, controlled_case_approval_generation_available=False,
                        controlled_case_approval_repark_available=False, controlled_case_approval_progress_available=False)
                    if mode == 'read_incompatible':
                        caps = replace(caps, controlled_case_checkpoint_max_version=7)

                waits = ControlledCaseApprovalWaits(tasks, projection=projection)
                continuation = ControlledCaseApprovalContinuations(ControlledCaseApprovalSubmission(waits))
                reparks = ControlledCaseApprovalReparks(continuation)
                if producing:
                    executor = ControlledCaseExecutor(task_store=tasks, graph_adapter=adapter,
                        approval_continuations=continuation, framework_capabilities=caps)
                runtime = ControlledCaseRuntime(runtime_service=runtime_service, session_service=sessions,
                    assessment_service=ControlledCaseAssessments(tasks), settlement_service=ControlledCaseSettlements(tasks),
                    executor=executor, approval_wait_service=waits, approval_repark_service=reparks)
                dispatcher._controlled_case_runtime = runtime
                dispatcher.set_framework_capabilities(caps)
                if settlement_recovery:
                    from functools import partial
                    from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
                    from src.runtime.controlled_case_settlement_recovery import ControlledCaseSettlementRecovery

                    # Same stateless, per-delivery reader factory as main.py;
                    # only this test instance grants these writer capabilities.
                    dispatcher._controlled_case_settlements = ControlledCaseSettlementRecovery(tasks,
                        controlled_case_reader_factory=partial(ControlledCaseResultReader, tasks,
                            approval_continuations=continuation))
                    resources.acquire = runtime.require_dispatch_ready = runtime.execute = forbidden
                    tasks.claim = tasks.claim_controlled_case = runtime.claim_approval_delivery = forbidden
                    ControlledCaseGraphAdapter.execute = ControlledCaseGraphAdapter.execute_frozen = forbidden
                queue = RedisTaskQueue(settings.database.redis_url,
                    stream=settings.orchestration.agent_task_v2_stream, group='scoped-settlement', client=redis)
                await queue.connect()
                async def pause():
                    await redis.rpush(gate, mode)
                    assert await redis.blpop(gate + ':release', timeout=60), 'Approval producer kill gate timed out'
                def pause_sync():
                    with SyncRedis.from_url(settings.database.redis_url, decode_responses=True, socket_timeout=65) as sync:
                        sync.rpush(gate, mode)
                        assert sync.blpop(gate + ':release', timeout=60), 'Approval transaction kill gate timed out'

                if mode == 'after_claim':
                    claim = runtime.claim_approval_delivery
                    async def claimed(*args, **kwargs):
                        result = await claim(*args, **kwargs)
                        await pause()
                        return result
                    runtime.claim_approval_delivery = claimed
                elif mode == 'before_progress':
                    retain = reparks._progress.retain
                    async def retain_pause(*args, **kwargs):
                        await pause()
                        return await retain(*args, **kwargs)
                    reparks._progress.retain = retain_pause
                elif mode in {'progress_transaction', 'repark_transaction'}:
                    append = store.append_event_in_transaction
                    target = ('test_run.case_approval_progress_retained' if mode == 'progress_transaction'
                        else 'test_run.case_approval_reparked')
                    def append_pause(*args, **kwargs):
                        result = append(*args, **kwargs)
                        if args[2].type == target:
                            pause_sync()
                        return result
                    store.append_event_in_transaction = append_pause
                elif mode in {'progress_reply', 'repark_reply'}:
                    service, name = (reparks._progress, '_retain') if mode == 'progress_reply' else (reparks, '_repark')
                    original_call = getattr(service, name)
                    def committed(*args, **kwargs):
                        result = original_call(*args, **kwargs)
                        pause_sync()  # Original connection context has committed.
                        return result
                    setattr(service, name, committed)
                elif mode == 'before_redis_ack':
                    ack = queue.ack_owned
                    async def ack_pause(*args, **kwargs):
                        await pause()
                        return await ack(*args, **kwargs)
                    queue.ack_owned = ack_pause
                if not producing:
                    RuntimeExecutionOwner.__init__ = forbidden
                    resources.acquire = runtime.require_dispatch_ready = forbidden
                    for name in ('claim', 'begin', 'prepare_delivery', 'apply_decision'):
                        setattr(continuation, name, forbidden)
                    projection.project_many_in_transaction = reparks._progress.retain = reparks.repark = forbidden
                    ControlledCaseGraphAdapter.execute = ControlledCaseGraphAdapter.execute_frozen = forbidden
                    ModelRuntimeService.resolve_langchain_chat_model = forbidden
                    prohibit_read_writes(tasks)

                processed = await RedisTaskWorker(queue, consumer='approval-producer-' + mode,
                    handler=lambda item: dispatcher.handle_v2(item, worker_id='approval-producer-' + mode),
                    block_ms=0, reclaim_idle_ms=300, task_timeout_seconds=90).run_once()
                assert mode not in windows, 'Original approval producer missed its hard-kill window'
                result = {'processed': processed}
                if settlement_recovery:
                    result['recovery_ports'] = {name: getattr(caps, name) for name in recovery_flags}
                if processed:
                    result['receipt'] = (await runtime.acknowledge_delivery(raw, capabilities=caps)).model_dump(mode='json')
                await redis.rpush(gate, json.dumps(result))
            finally:
                if provider is not None:
                    await provider.close()
                await redis.aclose()
    asyncio.run(work())
