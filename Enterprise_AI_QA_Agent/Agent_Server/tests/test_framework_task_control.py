from __future__ import annotations

import asyncio
import multiprocessing
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from langgraph.checkpoint.base import empty_checkpoint

from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.store import ContinuationLeaseLostError
from src.runtime.execution_context import framework_owner_scope
from src.schemas.session import ApprovalDecisionRequest
from tests.framework_worker_diagnostics import framework_worker_process
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness, config
from tests.test_framework_approval_projection import projection_harness
from tests.test_framework_approval_continuation import continuation_harness, claim_decision, receipt
from tests.test_framework_approval_runtime import runtime_harness, resume
from tests.test_runtime_binding_persistence import make_binding, make_command, make_message, make_payload


async def wait_gate(redis, key, timeout, *, process=None):
    # Keep each Redis wait below the installed client's 5-second socket timeout.
    try:
        async with asyncio.timeout(timeout):
            while True:
                value = await redis.blpop(key, timeout=1)
                if value is not None:
                    return value
    except TimeoutError as exc:
        if process is not None:
            # The original deadline/exception survives; observe before cleanup
            # terminates the child. Never render process arguments or gate keys.
            exc.add_note(f"Worker gate timed out after {timeout:g}s: pid={process.pid}, "
                f"alive={process.is_alive()}, exitcode={process.exitcode}")
        raise


def _run_framework_worker(
    settings,
    prefix,
    binding,
    pause_at,
    recovery_mode,
    *,
    tool_key="inspect_value",
    safe_tool=False,
    model_transport=None,
    model_url=None,
    worker_id=None,
    ordinary_before_approval=False,
):
    request_pause_inflight = pause_at.startswith("pause_")
    if request_pause_inflight:
        pause_at = pause_at.removeprefix("pause_")
    from redis.asyncio import Redis
    from redis import Redis as SyncRedis
    from time import monotonic
    from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
    from src.application.runtime.tool_job_service import ToolJobService
    from src.infrastructure.redis_task_queue import RedisTaskQueue
    from src.registry.tools import ToolRegistry
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
    from src.runtime.postgres_tool_job_store import PostgresToolJobStore
    from src.runtime.redis_task_worker import RedisTaskWorker
    from src.schemas.agent import ToolDescriptor
    from tests.test_agent_task_dispatch import build_services, Runtime, fixture_resources
    from tests.test_framework_approval_runtime import build_runtime

    async def run():
        redis = Redis.from_url(settings.database.redis_url, decode_responses=True)
        resources = fixture_resources(settings, prefix, redis)
        await resources.connect()
        h = SimpleNamespace(settings=settings, effects=[], registry=ToolRegistry())
        h.store, tasks, sessions, dispatcher = build_services(settings, Runtime(), resources)
        h.jobs = ToolJobService(PostgresToolJobStore(settings))
        h.provider = DeepAgentCheckpointProvider(settings)
        h.registry.register_dynamic(ToolDescriptor(key="inspect_value", name="Inspect value", category="execution",
            description="Inspect a test value", permission_level="safe" if safe_tool else "ask", input_schema={"type": "object",
                "properties": {"value": {"type": "string"}}, "required": ["value"]}), "inspect_value")
        if tool_key not in {"inspect_value", "api-test-runner"}:
            from src.registry.tools import ToolModule

            # Same explicitly selected synthetic tool as the parent fixture.
            h.registry._tools[tool_key] = ToolModule(
                h.registry.get("inspect_value").model_copy(update={"key": tool_key}), tool_key)
        if model_transport is None and model_url is None:
            build_runtime(h)
        else:
            if not model_transport or not model_url:
                raise ValueError("Both model_transport and model_url are required for the controlled Worker model.")
            from src.application.models.framework_model_call_policy import FrameworkModelCallPolicy
            from src.application.models.model_runtime_service import ModelRuntimeService
            from src.runtime.postgres_framework_model_calls import PostgresFrameworkModelCalls
            from tests.test_framework_chat_models import _config

            model_config = _config(model_transport, model_url, key="fake")
            model_calls = PostgresFrameworkModelCalls(settings)
            model_policy = FrameworkModelCallPolicy(
                calls=model_calls,
                model_config_resolver=lambda key: model_config,
            )
            build_runtime(h, model_call_policy=model_policy)
            model_runtime = ModelRuntimeService(
                SimpleNamespace(get_runtime_config=lambda key: model_config),
                settings,
            )
            h.runtime._model_runtime_service = model_runtime
            h.runtime._deep_agent_bound_runtime_adapter._model_resolver = model_runtime.resolve_langchain_chat_model
        sessions._runtime_service = h.runtime
        if ordinary_before_approval:
            from tests.test_framework_approval_runtime import register_ordinary_inspection

            register_ordinary_inspection(h.registry)

            async def forbidden_repeat(arguments, context):
                await redis.incr(f"{prefix}:ordinary-repeat")
                raise AssertionError("Cold Worker must not repeat the prior ordinary tool")

            h.runtime._tool_runtime_service._handlers["inspect_readonly"] = forbidden_repeat
        if recovery_mode in {"settled-model-continue", "settled-summary-continue"}:
            from src.application.artifacts.artifact_storage_service import ArtifactStorageService
            from src.application.models.framework_model_evidence import FrameworkModelEvidence

            model_policy._evidence = FrameworkModelEvidence(
                objects=ArtifactStorageService(settings), writes=model_calls)
        if recovery_mode == "settled-summary-continue":
            from src.application.deep_agents import model_call_middleware

            summary_defaults = model_call_middleware.compute_summarization_defaults

            def small_summary_context(model):
                return {**summary_defaults(model), "trigger": ("messages", 2),
                    "keep": ("messages", 1), "truncate_args_settings": None}

            model_call_middleware.compute_summarization_defaults = small_summary_context
        dispatcher.set_framework_capabilities(FrameworkWorkerCapabilities(binding.dependency_lock_sha256, True))
        worker_name = worker_id or "separate-framework-worker"
        prepare = h.runtime._framework_approval_continuation.prepare
        settle = h.runtime._framework_approval_continuation.settle
        reconcile = h.runtime.reconcile_framework_task
        append_event = tasks._event
        adapter = h.runtime._deep_agent_bound_runtime_adapter
        execute_adapter = adapter.execute

        async def pause():
            # A killed child may retain a multiprocessing.Event semaphore. Redis
            # gates survive termination without a parent touching that semaphore.
            await redis.rpush(f"{prefix}:control:entered", pause_at)
            await wait_gate(redis, f"{prefix}:control:release",
                60 if pause_at == "before_message_execution" else 25)

        if pause_at == "after_child_pause_applied":
            h.runtime._deep_agent_pause_requests_enabled = True
            h.runtime._deep_agent_subagent_pause_enabled = True
            h.runtime._deep_agent_read_only_filesystem_enabled = True
            h.runtime._deep_agent_cognitive_subagents_enabled = True
            h.runtime._framework_capabilities = FrameworkWorkerCapabilities(binding.dependency_lock_sha256, True)
            send = model_policy.invoke

            async def hold_child_response(**kwargs):
                response = await send(**kwargs)
                if kwargs["purpose"] == "subagent":
                    await redis.rpush(f"{prefix}:child-response", "settled")
                    await wait_gate(redis, f"{prefix}:child-return", 25)
                return response

            model_policy.invoke = hold_child_response
        pause_ack_targets = {
            "after_child_pause_applied": "runtime.pause_applied",
            "after_child_turn_paused": "turn.paused",
            "after_child_snapshot_event": "runtime.resumable_snapshot_saved",
        }
        if pause_at in pause_ack_targets:
            from src.runtime.session_event_sink import SessionEventSink

            persist = SessionEventSink.persist
            target_event = pause_ack_targets[pause_at]

            async def hold_pause_ack(sink, event):
                await persist(sink, event)
                if event.type == target_event:
                    await pause()

            SessionEventSink.persist = hold_pause_ack
        if pause_at == "before_child_parking":
            build_pause = h.runtime._build_deep_agent_paused_result

            async def before_child_parking(*args, **kwargs):
                assert kwargs["native_pause"]["schema_version"] == 3
                await pause()
                return await build_pause(*args, **kwargs)

            h.runtime._build_deep_agent_paused_result = before_child_parking
        if pause_at == "after_safe_job_settlement":
            finish_output_processing = h.jobs.finish_output_processing

            async def settled_job_then_pause(*args, **kwargs):
                result = await finish_output_processing(*args, **kwargs)
                if result is not None and result.input_payload.get("value") == "C":
                    await pause()
                return result

            h.jobs.finish_output_processing = settled_job_then_pause

        if pause_at in {"after_model_settlement", "after_summary_and_main", "before_model_send", "before_request_persist",
                       "after_request_upload_intent", "before_model_reserve"}:
            if model_transport is None:
                raise ValueError("Settled model gate requires an explicit local provider transport")
            from langchain_core.messages import messages_to_dict
            from src.application.artifacts.artifact_storage_service import ArtifactStorageService
            from src.application.models.framework_model_evidence import FrameworkModelEvidence

            model_policy._evidence = FrameworkModelEvidence(
                objects=ArtifactStorageService(settings), writes=model_calls)
            if pause_at == "before_model_send":
                start_model = model_calls.start

                async def model_ready_then_pause(*args, **kwargs):
                    await pause()
                    return await start_model(*args, **kwargs)

                model_calls.start = model_ready_then_pause
            elif pause_at == "before_model_reserve":
                prepare_initial = model_calls.prepare_initial

                async def pause_before_reserve(*args, **kwargs):
                    await pause()
                    return await prepare_initial(*args, **kwargs)

                model_calls.prepare_initial = pause_before_reserve
            elif pause_at == "before_request_persist":
                store_request = model_policy._evidence.store_request

                async def request_ready_then_pause(*args, **kwargs):
                    await pause()
                    return await store_request(*args, **kwargs)

                model_policy._evidence.store_request = request_ready_then_pause
            elif pause_at == "after_request_upload_intent":
                prepare_upload = model_calls.prepare_evidence_upload

                async def prepare_upload_then_pause(*args, **kwargs):
                    result = await prepare_upload(*args, **kwargs)
                    if kwargs["stage"] == "request":
                        await pause()
                    return result

                model_calls.prepare_evidence_upload = prepare_upload_then_pause
            invoke_model = model_policy.invoke

            async def model_settled_then_pause(**kwargs):
                import json

                result = await invoke_model(**kwargs)
                if pause_at == "after_summary_and_main" and kwargs["purpose"] == "summary":
                    return result
                settled = await model_calls.snapshot(binding)
                candidates = [call for call in settled.calls
                    if (call.owner_task_id, call.owner_attempt_id, call.owner_epoch)
                    == (kwargs["owner"].task_id, kwargs["owner"].attempt_id, kwargs["owner"].owner_epoch)]
                if pause_at == "after_summary_and_main":
                    assert [item.intent.purpose for item in candidates] == ["summary", "agent"]
                    call = candidates[-1]
                else:
                    call, = candidates

                async def forbidden_send():
                    raise AssertionError("Completed graph selection cannot call its provider handler")

                restored = await invoke_model(
                    **{key: value for key, value in kwargs.items() if key not in {"send", "ready_call"}},
                    completed_response=call, send=forbidden_send)
                original_messages = result.result if hasattr(result, "result") else [result]
                assert restored.result == original_messages and await model_calls.snapshot(binding) == settled
                await redis.set(f"{prefix}:settled-model-consumed", "original-response")
                await redis.set(f"{prefix}:settled-model-oracle", json.dumps(messages_to_dict(original_messages)))
                await pause()
                return result

            if pause_at in {"after_model_settlement", "after_summary_and_main"}:
                model_policy.invoke = model_settled_then_pause

        async def prepare_with_pause(*args):
            if pause_at == "before_prepare":
                await pause()
            return await prepare(*args)

        api_runner_handler = (h.runtime._tool_runtime_service._handlers[tool_key]
            if tool_key == "api-test-runner" else None)

        async def counted_tool(arguments, context):
            if request_pause_inflight:
                await redis.rpush(f"{prefix}:pause-inflight:entered", "tool-running")
                await wait_gate(redis, f"{prefix}:pause-inflight:release", 25)
            if api_runner_handler is not None:
                result = await api_runner_handler(arguments, context)
                await redis.incr(f"{prefix}:framework-effects")
                if pause_at == "after_effect":
                    await pause()
                return result
            await redis.incr(f"{prefix}:framework-effects")
            if pause_at == "after_effect":
                await pause()
            return {"status": "completed", "summary": "cross-process tool evidence", "value": arguments["value"],
                **({"checks": [{"passed": True}]} if tool_key == "api-tester" else {})}

        async def settle_with_pause(*args, **kwargs):
            if pause_at == "after_native":
                await pause()
            result = await settle(*args, **kwargs)
            if pause_at == "after_applied":
                await pause()
            return result

        def event_with_pause(cur, row, event_type, payload):
            append_event(cur, row, event_type, payload)
            if pause_at == "reconcile_before_commit" and event_type == "framework.recovery_succeeded":
                # This hook runs inside the actual PostgreSQL transaction thread.
                # Kill after all writes, before commit; no mock rollback.
                with SyncRedis.from_url(settings.database.redis_url, decode_responses=True) as gate:
                    gate.rpush(f"{prefix}:control:entered", pause_at)
                    deadline = monotonic() + 25
                    while monotonic() < deadline:
                        if gate.blpop(f"{prefix}:control:release", timeout=1) is not None:
                            break
                    else:
                        raise TimeoutError("Reconciliation commit gate timed out")

        async def reconcile_with_pause(*args, **kwargs):
            result = await reconcile(*args, **kwargs)
            if pause_at == "reconcile_after_commit":
                await pause()
            return result

        async def counted_adapter(*args, **kwargs):
            await redis.incr(f"{prefix}:framework-adapter-calls")
            if pause_at == "after_native_adoption":
                await pause()
            result = await execute_adapter(*args, **kwargs)
            if pause_at == "after_child_pause_applied":
                import json

                await redis.set(f"{prefix}:child-pause-oracle", json.dumps({
                    "native_pause": result.metadata["native_pause"], "framework_messages": result.framework_messages}))
            if pause_at == "after_native_return":
                import json

                assert not result.interrupts
                await redis.set(f"{prefix}:terminal-message-oracle", json.dumps(result.framework_messages))
                await pause()
            if request_pause_inflight:
                import json

                await redis.set(f"{prefix}:pause-native-oracle", json.dumps(result.framework_messages))
            if pause_at == "after_applied" and not result.interrupts:
                import json
                from dataclasses import asdict

                # An oracle of the actual graph return, never recovery input.
                await redis.set(f"{prefix}:graph-return-oracle", json.dumps(asdict(result)))
            return result

        adapter.execute = counted_adapter
        if recovery_mode is not None and recovery_mode not in {
            "execution-drain", "settled-model-continue", "settled-summary-continue",
        }:
            def forbidden(*args, **kwargs):
                raise AssertionError("Finalization-only Worker cannot rerun graph/model/tool/verification/orchestration")

            h.runtime.execute_turn = h.runtime.resume_framework_approval = forbidden
            adapter.execute = forbidden
            adapter._model_resolver = forbidden
            h.runtime._tool_runtime_service.record_from_job = forbidden
            sessions._input_orchestrator_service.orchestrate_async = forbidden
            sessions._verification_service.build_results = forbidden
            if recovery_mode in {"ack", "drain", "settle", "settle-drain"}:
                sessions._finalize_runtime_result = forbidden
            if recovery_mode in {"settle", "settle-drain"}:
                sessions.execute_claimed_approval = forbidden
        if pause_at == "after_projected":
            from src.runtime.framework_message_stages import FrameworkMessageStages

            projected = FrameworkMessageStages.projected_approval
            async def projected_and_pause(self, *args, **kwargs):
                result = await projected(self, *args, **kwargs)
                await pause()
                return result
            FrameworkMessageStages.projected_approval = projected_and_pause
        elif pause_at == "before_resume":
            actual_resume = sessions.execute_claimed_resume

            async def resume_and_pause(*args, **kwargs):
                await pause()
                return await actual_resume(*args, **kwargs)

            sessions.execute_claimed_resume = resume_and_pause
        elif pause_at == "before_message_execution":
            actual_message_execution = sessions.execute_claimed_message

            async def message_execution_and_pause(*args, **kwargs):
                await pause()
                return await actual_message_execution(*args, **kwargs)

            sessions.execute_claimed_message = message_execution_and_pause
        elif pause_at == "settlement_after_claim":
            claim = tasks.claim
            async def claim_and_pause(*args, **kwargs):
                task = await claim(*args, **kwargs)
                await pause()
                return task
            tasks.claim = claim_and_pause
        elif pause_at in {"settlement_before_finish", "settlement_after_finish"}:
            finish = tasks.finish
            async def finish_and_pause(*args, **kwargs):
                if pause_at == "settlement_before_finish":
                    await pause()
                result = await finish(*args, **kwargs)
                if pause_at == "settlement_after_finish":
                    await pause()
                return result
            tasks.finish = finish_and_pause
        if pause_at == "before_asset":
            import json
            from src.runtime.framework_runtime_results import FrameworkRuntimeResults
            from src.schemas.framework_runtime_result import FrameworkRuntimeResult

            async def before_asset(self, owner, **kwargs):
                # Durable comparison oracle only; never supplied to recovery.
                await redis.set(f"{prefix}:asset-gap-oracle", json.dumps({
                    "runtime_result": FrameworkRuntimeResult.from_result(kwargs["runtime_result"]).model_dump(mode="json"),
                    "verification_results": [item.model_dump(mode="json") for item in kwargs["verification_results"]]}))
                await pause()
                raise AssertionError("Original Worker must be killed before asset persistence")

            FrameworkRuntimeResults.freeze = before_asset
        elif pause_at == "after_asset":
            async def before_finalization(**kwargs):
                await pause()
                raise AssertionError("Asset fault Worker must be killed before finalization")
            sessions._finalize_runtime_result = before_finalization
        elif pause_at in {"after_snapshot", "after_application_commit"}:
            method = "save_snapshot" if pause_at == "after_snapshot" else "save_session_with_events"
            save = getattr(sessions._store, method)
            async def save_and_pause(*args, **kwargs):
                result = await save(*args, **kwargs)
                await pause()
                return result
            setattr(sessions._store, method, save_and_pause)

        h.runtime._framework_approval_continuation.prepare = prepare_with_pause
        h.runtime._framework_approval_continuation.settle = settle_with_pause
        h.runtime.reconcile_framework_task = reconcile_with_pause
        tasks._event = event_with_pause
        h.runtime._tool_runtime_service._handlers[tool_key] = counted_tool
        queue = RedisTaskQueue(settings.database.redis_url, stream=settings.orchestration.agent_task_v2_stream,
            group="control-v2", client=redis)
        await queue.connect()
        try:
            worker = RedisTaskWorker(queue, consumer=worker_name,
                handler=lambda delivery: dispatcher.handle_v2(delivery, worker_id=worker_name), block_ms=1,
                batch_size=100 if recovery_mode in {"drain", "settle-drain", "execution-drain",
                    "settled-model-continue", "settled-summary-continue"} else 1,
                reclaim_idle_ms=1 if recovery_mode in {"drain", "settle-drain", "execution-drain",
                    "settled-model-continue", "settled-summary-continue"} else 120000)
            # Revocation fences the old attempt, so its delivery remains pending
            # (TaskDeferred). A later terminal redelivery will ACK without work.
            processed = await worker.run_once()
            if recovery_mode in {"settled-model-continue", "settled-summary-continue"}:
                # A long-lived consumer polls again after ACKing a stale
                # predecessor delivery; one run_once may only drain that PEL
                # entry while the newly queued recovery remains in the stream.
                for _ in range(3):
                    processed += await worker.run_once()
            await redis.set(f"{prefix}:worker-processed:{worker_name}", processed)
            if recovery_mode == "duplicate":
                assert processed == 0, "A duplicate delivery must defer while another Worker owns the task"
            elif recovery_mode in {"drain", "settle-drain", "execution-drain",
                    "settled-model-continue", "settled-summary-continue"}:
                assert processed >= 1
            else:
                assert processed == (0 if pause_at == "before_prepare" else 1)
        finally:
            await h.provider.close()
            await queue.close()
            await resources.close()

    asyncio.run(run())


async def interrupt(h):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url="http://test") as client:
        return await client.post(f"/sessions/{h.session_id}/interrupt", json={"source": "test", "reason": "stop now"})


def owner_row(h, *, expiration_diagnostics=False):
    diagnostics = (", clock_timestamp() AS observed_at, "
        "EXTRACT(EPOCH FROM (clock_timestamp() - expires_at)) * 1000 AS expiration_lag_ms"
        if expiration_diagnostics else "")
    with postgres_connect(h.settings) as connection, connection.cursor() as cur:
        cur.execute(f"SELECT *, expires_at <= clock_timestamp() AS expired{diagnostics} "
            f"FROM {h.settings.database.postgres_agent_task_table}_runtime WHERE binding_id=%s", (h.binding.binding_id,))
        return cur.fetchone()


@pytest.mark.asyncio
async def test_owner_snapshot_keeps_volatile_expiration_diagnostics_opt_in(checkpoint_harness):
    h = checkpoint_harness
    snapshot = owner_row(h)
    assert not {"observed_at", "expiration_lag_ms"}.intersection(snapshot)
    diagnostic = owner_row(h, expiration_diagnostics=True)
    assert set(diagnostic) == set(snapshot) | {"observed_at", "expiration_lag_ms"}
    assert diagnostic["expires_at"] == snapshot["expires_at"]
    assert diagnostic["execution_state"] == snapshot["execution_state"]
    assert diagnostic["observed_at"].tzinfo is not None and diagnostic["expiration_lag_ms"] is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("started", [False, True])
async def test_http_interrupt_revokes_owner_before_worker_poll_and_blocks_late_writes(checkpoint_harness, started):
    h = checkpoint_harness
    if started:
        await h.tasks.begin(h.owner, resource_id="control-test", fencing_token=1)
    async with h.provider.open(owner=h.owner.runtime_owner) as saver:
        checkpoint = await saver.aput(config(h), empty_checkpoint(), {}, {}) if started else None
        response = await interrupt(h)
        assert response.status_code == 200, response.text
        assert response.json()["control_state"] == "interrupted"
        assert not response.json()["is_resumable"]
        saved = await h.tasks.get(h.owner.id)
        assert saved.status == "interrupted" and saved.attempt_no == 1
        assert await h.tasks.interrupt_requested(saved.id)
        revoked = owner_row(h, expiration_diagnostics=True)
        assert revoked["execution_state"] == "interrupted" and revoked["expired"], (
            f"Interrupted owner expiration mismatch: state={revoked['execution_state']}, "
            f"expires_at={revoked['expires_at']}, observed_at={revoked['observed_at']}, "
            f"expiration_lag_ms={revoked['expiration_lag_ms']}")
        assert not await h.tasks.renew_framework_execution(h.owner, 60)
        with pytest.raises(ContinuationLeaseLostError):
            await saver.aput(config(h), empty_checkpoint(), {}, {})
        with pytest.raises(ContinuationLeaseLostError):
            await saver.aput_writes(checkpoint or config(h), [("result", "late")], "late-tool")
        with pytest.raises(ContinuationLeaseLostError):
            await h.tasks.finish(h.owner, status="completed")
        stored = await saver.aget_tuple(config(h))
        assert stored is None if checkpoint is None else stored.checkpoint["id"] == checkpoint["configurable"]["checkpoint_id"]
    replacement = await h.tasks.claim(saved.id, worker_id="must-not-reclaim", expected_binding=h.binding)
    assert replacement.status == "interrupted" and replacement.attempt_no == 1
    events_before = await h.store.list_events(h.session_id, limit=None)
    again = await interrupt(h)
    assert again.status_code == 200 and len(await h.store.list_events(h.session_id, limit=None)) == len(events_before)


@pytest.mark.asyncio
async def test_waiting_turn_interrupt_keeps_decisions_but_cancels_continuations_only(runtime_harness):
    h = runtime_harness
    proposal = h.proposals["B"]
    accepted = await h.dispatcher.submit_approval(h.session_id, proposal.approval.id,
        ApprovalDecisionRequest(decision="approved"))
    new_binding = make_binding(h.session_id, f"next-{uuid4().hex}")
    future = await h.tasks.submit_v2(make_command(h, new_binding),
        make_payload().model_copy(update={"submit_mode": "queued"}), make_message(h, new_binding), idempotency_key=uuid4().hex)
    response = await interrupt(h)
    assert response.status_code == 200 and response.json()["status"] == "interrupted", response.text
    assert response.json()["control_state"] == "interrupted" and response.json()["pending_approvals"] == []
    assert (await h.tasks.get(accepted.task.id)).status == "cancelled"
    assert (await h.tasks.get(future.id)).status == "queued"
    assert owner_row(h)["execution_state"] == "interrupted"
    assert receipt(h).state == "queued" and receipt(h).applied_at is None
    approvals = {item.id: item for item in await h.store.list_approvals(h.session_id)}
    assert approvals[proposal.approval.id].status.value == "approved"
    assert approvals[h.proposals["A"].approval.id].status.value == "pending"
    with pytest.raises(ValueError):
        await h.dispatcher.submit_approval(h.session_id, h.proposals["A"].approval.id, ApprovalDecisionRequest(decision="approved"))
    assert h.effects == []


@pytest.mark.asyncio
async def test_waiting_native_interrupt_without_pending_task_can_be_stopped(runtime_harness):
    h = runtime_harness
    response = await interrupt(h)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "interrupted" and not response.json()["is_resumable"]
    assert owner_row(h)["execution_state"] == "interrupted"
    assert len(await h.tasks.list_session(h.session_id)) == 1  # Completed initial task is preserved.
    assert receipt(h) is None and h.effects == []
    assert response.json()["pending_approvals"] == []
    assert {item["phase"] for item in response.json()["framework_approval_progress"]} == {"recovery_required"}


@pytest.mark.asyncio
async def test_interrupt_preserves_unknown_tool_effect_for_reconciliation(runtime_harness):
    h = runtime_harness
    task = await claim_decision(h)
    with framework_owner_scope(task.runtime_owner):
        job = await h.jobs.claim_execution(h.proposals["B"].job.id)
    assert job.status.value == "running"
    response = await interrupt(h)
    assert response.status_code == 200
    assert (await h.tasks.get(task.id)).status == "interrupted"
    current = await h.jobs.get_job(job.id)
    assert current.status.value == "running" and current.output_payload == {}
    assert receipt(h).applied_at is None
    assert next(item for item in response.json()["framework_approval_progress"]
        if item["approval_id"] == task.reference_id)["phase"] == "recovery_required"


@pytest.mark.asyncio
async def test_interrupt_does_not_undo_an_already_applied_tool_result(runtime_harness):
    h = runtime_harness
    task = await claim_decision(h)
    await resume(h, task)
    applied = receipt(h)
    response = await interrupt(h)
    assert response.status_code == 200
    assert (await h.tasks.get(task.id)).status == "interrupted"
    assert receipt(h) == applied and (await h.jobs.get_job(h.proposals["B"].job.id)).status.value == "completed"
    by_id = {item["approval_id"]: item for item in response.json()["framework_approval_progress"]}
    assert by_id[task.reference_id]["phase"] == "applied"
    assert by_id[h.proposals["A"].approval.id]["phase"] == "recovery_required"
    assert len(h.effects) == 1 and response.json()["pending_approvals"] == []


@pytest.mark.asyncio
async def test_interrupting_followup_revokes_previous_framework_owner_atomically(checkpoint_harness, monkeypatch):
    h = checkpoint_harness
    await h.tasks.begin(h.owner, resource_id="control-test", fencing_token=1)
    next_binding = make_binding(h.session_id, f"next-{uuid4().hex}")
    command, message = make_command(h, next_binding), make_message(h, next_binding)
    payload = make_payload().model_copy(update={"submit_mode": "queued", "interrupt_if_busy": True})
    original = h.tasks._event

    def fail(cur, row, event_type, data):
        if event_type == "input.queued":
            raise ConnectionError("injected followup admission rollback")
        return original(cur, row, event_type, data)

    monkeypatch.setattr(h.tasks, "_event", fail)
    with pytest.raises(ConnectionError):
        await h.tasks.submit_v2(command, payload, message, idempotency_key="followup")
    assert (await h.tasks.get(h.owner.id)).status == "running" and owner_row(h)["execution_state"] == "running"
    monkeypatch.setattr(h.tasks, "_event", original)
    accepted = await h.tasks.submit_v2(command, payload, message, idempotency_key="followup")
    assert (await h.tasks.get(h.owner.id)).status == "interrupted"
    assert owner_row(h)["execution_state"] == "interrupted"
    assert accepted.status == "queued" and accepted.runtime_binding == next_binding
    assert not await h.tasks.renew_framework_execution(h.owner, 60)


@pytest.mark.asyncio
async def test_interrupt_if_busy_does_not_cancel_its_own_new_idle_turn(harness):
    h = harness
    binding = make_binding(h.session_id, f"new-{uuid4().hex}")
    accepted = await h.tasks.submit_v2(make_command(h, binding),
        make_payload().model_copy(update={"interrupt_if_busy": True}), make_message(h, binding), idempotency_key=uuid4().hex)
    assert (await h.tasks.get(accepted.id)).status == "queued"
    claimed = await h.tasks.claim(accepted.id, worker_id="new-turn", expected_binding=binding)
    assert claimed.status == "claimed" and claimed.runtime_owner.owner_epoch == 1


@pytest.mark.asyncio
async def test_queued_framework_turn_is_cancelled_without_allocating_an_attempt(harness):
    h = harness
    binding = make_binding(h.session_id, f"new-{uuid4().hex}")
    task = await h.tasks.submit_v2(make_command(h, binding), make_payload(), make_message(h, binding), idempotency_key=uuid4().hex)
    response = await interrupt(h)
    assert response.status_code == 200, response.text
    saved = await h.tasks.claim(task.id, worker_id="no-execution", expected_binding=binding)
    assert saved.status == "cancelled" and saved.attempt_no == 0 and saved.attempt_id is None


@pytest.mark.asyncio
async def test_interrupt_targets_active_continuation_ahead_of_earlier_future_input(runtime_harness):
    h = runtime_harness
    future_binding = make_binding(h.session_id, f"future-{uuid4().hex}")
    future = await h.tasks.submit_v2(make_command(h, future_binding),
        make_payload().model_copy(update={"submit_mode": "queued"}), make_message(h, future_binding), idempotency_key=uuid4().hex)
    active = await claim_decision(h)
    response = await interrupt(h)
    assert response.status_code == 200
    assert (await h.tasks.get(active.id)).status == "interrupted"
    assert (await h.tasks.get(future.id)).status == "queued"


@pytest.mark.asyncio
async def test_http_revocation_stops_a_separate_native_framework_worker_before_dispatch(runtime_harness):
    from src.infrastructure.redis_task_queue import RedisTaskQueue

    h = runtime_harness
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:control:v2"
    queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
        group="control-v2", client=h.redis)
    await queue.connect()
    accepted = await h.dispatcher.submit_approval(h.session_id, h.proposals["B"].approval.id,
        ApprovalDecisionRequest(decision="approved"))
    assert await h.outbox.relay_once(queue) == 1
    ctx = multiprocessing.get_context("spawn")
    process = ctx.Process(target=framework_worker_process,
        args=(h.settings, h.prefix, h.binding, "before_prepare"))
    try:
        process.start()
        phase = await wait_gate(h.redis, f"{h.prefix}:control:entered", 20, process=process)
        assert phase and phase[1] == "before_prepare", f"worker exit code: {process.exitcode}"
        response = await interrupt(h)
        assert response.status_code == 200, response.text
        assert (await h.tasks.get(accepted.task.id)).status == "interrupted"
        await h.redis.rpush(f"{h.prefix}:control:release", "continue")
        await asyncio.to_thread(process.join, 15)
        assert process.exitcode == 0
        assert await h.redis.get(f"{h.prefix}:framework-effects") is None
        job = await h.jobs.get_job(h.proposals["B"].job.id)
        assert job.status.value == "waiting_approval" and job.started_at is None
        assert receipt(h).state == "queued" and receipt(h).applied_at is None
        assert (await h.tasks.claim(accepted.task.id, worker_id="redelivery", expected_binding=h.binding)).status == "interrupted"
    finally:
        await h.redis.rpush(f"{h.prefix}:control:release", "continue")
        if process.is_alive():
            process.terminate()
        await asyncio.to_thread(process.join, 5)


@pytest.mark.asyncio
async def test_hard_killed_native_worker_leaves_unknown_effect_and_terminal_task_for_reconciliation(runtime_harness):
    from src.infrastructure.redis_task_queue import RedisTaskQueue

    h = runtime_harness
    h.settings.orchestration.agent_task_v2_stream = f"{h.prefix}:control:v2"
    queue = RedisTaskQueue(h.settings.database.redis_url, stream=h.settings.orchestration.agent_task_v2_stream,
        group="control-v2", client=h.redis)
    await queue.connect()
    accepted = await h.dispatcher.submit_approval(h.session_id, h.proposals["B"].approval.id,
        ApprovalDecisionRequest(decision="approved"))
    assert await h.outbox.relay_once(queue) == 1
    ctx = multiprocessing.get_context("spawn")
    process = ctx.Process(target=framework_worker_process,
        args=(h.settings, h.prefix, h.binding, "after_effect"))
    try:
        process.start()
        phase = await wait_gate(h.redis, f"{h.prefix}:control:entered", 20, process=process)
        assert phase and phase[1] == "after_effect", f"worker exit code: {process.exitcode}"
        assert await h.redis.get(f"{h.prefix}:framework-effects") == "1"
        process.terminate()
        await asyncio.to_thread(process.join, 10)
        assert process.exitcode is not None and process.exitcode != 0
        prior = await h.tasks.get(accepted.task.id)
        assert prior.status == "running"
        assert await h.store.renew_turn_execution(h.session_id, prior.lease_token, 0)
        settled = await h.tasks.claim(prior.id, worker_id="recovery-observer", expected_binding=h.binding)
        assert settled.status == "recovery_required" and settled.attempt_no == 1
        again = await h.tasks.claim(prior.id, worker_id="duplicate-observer", expected_binding=h.binding)
        assert again.status == "recovery_required" and again.attempt_no == 1
        assert await h.redis.get(f"{h.prefix}:framework-effects") == "1"
        assert (await h.jobs.get_job(h.proposals["B"].job.id)).status.value == "running"
        assert receipt(h).applied_at is None and receipt(h, "A") is None
    finally:
        await h.redis.rpush(f"{h.prefix}:control:release", "continue")
        if process.is_alive():
            process.terminate()
        await asyncio.to_thread(process.join, 5)


@pytest.mark.asyncio
@pytest.mark.parametrize("renewal_outcome", ["rejected", "exception"])
async def test_framework_heartbeat_failure_logs_safe_owner_identity_and_steady_window(renewal_outcome, caplog):
    import json

    from src.application.sessions.session_service import SessionService
    from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT

    owner = SimpleNamespace(
        task_id="task-diagnostic-17",
        attempt_id="attempt-diagnostic-3",
        worker_id="worker-diagnostic-2",
        binding=SimpleNamespace(binding_id="binding-diagnostic"),
        owner_epoch=7,
        owner_token="private-owner-token",
    )
    task = SimpleNamespace(
        id=owner.task_id,
        attempt_id=owner.attempt_id,
        worker_id=owner.worker_id,
        runtime_binding=owner.binding,
        runtime_owner=owner,
        lease_token="private-lease-token",
    )
    interruptions = []

    class AgentTaskStore:
        async def renew_framework_execution(self, renewed_task, lease_seconds):
            assert renewed_task is task and lease_seconds == 3
            if renewal_outcome == "exception":
                raise RuntimeError("private renewal details")
            return False

    service = object.__new__(SessionService)
    service._turn_execution_heartbeat_seconds = 0
    service._turn_execution_lease_seconds = 3
    service._agent_task_store = AgentTaskStore()
    service._runtime_service = SimpleNamespace(
        request_interrupt=lambda session_id, reason: interruptions.append((session_id, reason))
    )
    expected_event = ("turn_execution_heartbeat_renewal_failed" if renewal_outcome == "exception"
        else "turn_execution_heartbeat_lease_lost")

    with caplog.at_level("ERROR", logger="src.application.sessions.session_service"):
        if renewal_outcome == "exception":
            with pytest.raises(RuntimeError, match="private renewal details"):
                await service._keep_turn_execution_alive(
                    session_id="session-diagnostic",
                    lease_token=task.lease_token,
                    stop_event=asyncio.Event(),
                    framework_task=task,
                )
        else:
            assert await service._keep_turn_execution_alive(
                session_id="session-diagnostic",
                lease_token=task.lease_token,
                stop_event=asyncio.Event(),
                framework_task=task,
            ) is False

    record, = [item for item in caplog.records if item.getMessage() == expected_event]
    assert record.task_id == owner.task_id
    assert record.attempt_id == owner.attempt_id and record.worker_id == owner.worker_id
    assert record.binding_id == owner.binding.binding_id and record.owner_epoch == owner.owner_epoch
    assert record.heartbeat_operation == "framework_execution_renew"
    assert type(record.start_steady_ns) is int and type(record.end_steady_ns) is int
    assert record.end_steady_ns >= record.start_steady_ns
    assert record.operation_seconds == pytest.approx(
        (record.end_steady_ns - record.start_steady_ns) / 1_000_000_000
    )
    if renewal_outcome == "exception":
        assert record.error_type == "RuntimeError"
        assert record.heartbeat_failure_reason == "renewal_exception"
        assert not interruptions
    else:
        assert record.heartbeat_failure_reason == "lease_rejected"
        assert interruptions and interruptions[0][0] == "session-diagnostic"

    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    diagnostics = json.loads(rendered.split(" diagnostics=", 1)[1])
    assert diagnostics["task_id"] == owner.task_id
    assert diagnostics["binding_id"] == owner.binding.binding_id
    assert diagnostics["owner_epoch"] == owner.owner_epoch
    assert diagnostics["heartbeat_operation"] == "framework_execution_renew"
    assert diagnostics["heartbeat_failure_reason"] == (
        "renewal_exception" if renewal_outcome == "exception" else "lease_rejected"
    )
    assert diagnostics["start_steady_ns"] == record.start_steady_ns
    assert diagnostics["end_steady_ns"] == record.end_steady_ns
    assert owner.attempt_id in rendered and owner.worker_id in rendered
    assert "private-owner-token" not in rendered and "private-lease-token" not in rendered
    assert "private renewal details" not in rendered


@pytest.mark.asyncio
async def test_initial_resume_renewal_denied_has_no_interrupted_projection_to_wait_for():
    from src.application.sessions.session_service import SessionService

    service = object.__new__(SessionService)
    service._turn_execution_lease_seconds = 2
    service._turn_execution_heartbeat_seconds = .1
    stop = asyncio.Event()
    task = SimpleNamespace(runtime_owner=None)
    settled = []

    async def reject_renewal(current, seconds):
        assert current is task and seconds == 2
        return False

    async def durable_interrupt(*_args):
        settled.append("attempted")
        return True

    service._agent_task_store = SimpleNamespace(renew_framework_execution=reject_renewal)
    service._is_durable_framework_user_interrupt = durable_interrupt
    heartbeat = asyncio.create_task(service._keep_turn_execution_alive(
        session_id="resume-before-admission", lease_token="test", stop_event=stop,
        framework_task=task))
    with pytest.raises(ContinuationLeaseLostError, match="heartbeat cannot confirm ownership"):
        await asyncio.wait_for(service._await_owned_execution(
            "resume-before-admission", heartbeat, asyncio.Event().wait, framework_task=task), timeout=1)
    assert heartbeat.done() and not settled


@pytest.mark.asyncio
async def test_session_ownership_lost_log_includes_captured_framework_owner(caplog):
    from src.application.sessions.session_service import SessionService
    from src.runtime.store import ContinuationLeaseLostError

    owner = SimpleNamespace(
        task_id="task-owner-lost",
        attempt_id="attempt-owner-lost",
        worker_id="worker-owner-lost",
        binding=SimpleNamespace(binding_id="binding-owner-lost"),
        owner_epoch=11,
        owner_token="private-owner-token",
    )
    task = SimpleNamespace(runtime_owner=owner)

    async def already_lost():
        return False

    heartbeat = asyncio.create_task(already_lost())
    await heartbeat
    service = object.__new__(SessionService)
    with caplog.at_level("ERROR", logger="src.application.sessions.session_service"):
        with pytest.raises(ContinuationLeaseLostError):
            await service._await_owned_execution(
                "session-owner-lost", heartbeat, lambda: None, framework_task=task
            )

    record, = [item for item in caplog.records if item.getMessage() == "session_execution_ownership_lost"]
    assert record.task_id == owner.task_id
    assert record.attempt_id == owner.attempt_id and record.worker_id == owner.worker_id
    assert record.binding_id == owner.binding.binding_id and record.owner_epoch == owner.owner_epoch
    assert "private-owner-token" not in repr(record.__dict__)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_status", "interrupt_requested", "error_code", "user_stop"),
    [
        ("interrupted", True, "user_interrupted_framework_turn", True),
        ("recovery_required", False, "execution_owner_expired", False),
    ],
    ids=["durable-user-stop", "unexpected-owner-expiry"],
)
async def test_framework_owner_revocation_only_settles_durable_user_interrupt(
    task_status, interrupt_requested, error_code, user_stop,
):
    from src.application.sessions.session_service import SessionService

    binding = SimpleNamespace(binding_id="binding-user-stop")
    owner = SimpleNamespace(
        task_id="task-user-stop",
        attempt_id="attempt-user-stop",
        attempt_no=1,
        worker_id="worker-user-stop",
        owner_token="lease-user-stop",
        binding=binding,
        owner_epoch=9,
    )
    task = SimpleNamespace(
        id=owner.task_id,
        session_id="session-user-stop",
        turn_id="turn-user-stop",
        attempt_id=owner.attempt_id,
        attempt_no=owner.attempt_no,
        worker_id=owner.worker_id,
        runtime_binding=binding,
        runtime_owner=owner,
        lease_token=owner.owner_token,
    )
    interrupted = SimpleNamespace(
        id=task.id,
        session_id=task.session_id,
        turn_id=task.turn_id,
        attempt_id=task.attempt_id,
        attempt_no=task.attempt_no,
        worker_id=task.worker_id,
        runtime_binding=binding,
        lease_token=task.lease_token,
        status=task_status,
        interrupt_requested=interrupt_requested,
        error_code=error_code,
    )

    class _TaskStore:
        async def get(self, task_id):
            assert task_id == task.id
            return interrupted

        async def interrupt_requested(self, task_id):
            assert task_id == task.id
            return interrupt_requested

    service = object.__new__(SessionService)
    service._agent_task_store = _TaskStore()
    stop_applied = asyncio.Event()
    execution_started = asyncio.Event()

    async def heartbeat_reports_revoked_owner():
        await stop_applied.wait()
        return False

    async def execution_returns_its_interrupted_projection():
        execution_started.set()
        await stop_applied.wait()
        await asyncio.sleep(0)
        return "persisted interrupted projection"

    heartbeat = asyncio.create_task(heartbeat_reports_revoked_owner())
    waiting = asyncio.create_task(service._await_owned_execution(
        "session-user-stop",
        heartbeat,
        execution_returns_its_interrupted_projection,
        framework_task=task,
    ))
    await asyncio.wait_for(execution_started.wait(), timeout=1)
    stop_applied.set()

    if user_stop:
        assert await asyncio.wait_for(waiting, timeout=1) == "persisted interrupted projection"
    else:
        with pytest.raises(ContinuationLeaseLostError):
            await asyncio.wait_for(waiting, timeout=1)
