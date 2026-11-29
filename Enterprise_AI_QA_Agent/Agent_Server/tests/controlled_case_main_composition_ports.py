"""Inspect actual main/CLI lifespan ports without replacing production providers."""
import asyncio
from dataclasses import fields, replace
import json
import sys


def case_writers(caps):
    # Same explicit execution boundary as the configuration contract (§822).
    excluded = {"controlled_case_repark_admission_available", "controlled_case_repark_writer_available"}
    assert all(getattr(caps, name) is False for name in excluded)
    return {field.name: getattr(caps, field.name) for field in fields(caps)
        if field.name.startswith("controlled_case") and field.name.endswith("_available")
        and field.name not in excluded}


def inspect_ports(app, *, configured=False, execution=False):
    from src.runtime.controlled_case_result_reader import ControlledCaseResultReader
    from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities

    dispatcher = app.state.agent_task_dispatcher
    runtime = dispatcher._controlled_case_runtime
    executor = runtime._executor
    continuation = executor._approval_continuations
    assert continuation is not None, "main omitted the dedicated approval continuation"
    assert runtime._approval_reparks is not None, "main omitted original approval return parking"
    assert runtime._approval_reparks._continuations is continuation
    assert continuation._submission._waits is runtime._approval_waits
    assert dispatcher._controlled_case_approval_submission is continuation._submission
    assert app.state.test_run_execution_service._controlled_case_approval_dispatcher is dispatcher
    initial = dispatcher._controlled_case_submission
    assert initial is not None, "main omitted the original initial admission port"
    assert app.state.test_run_execution_service._controlled_case_initial_dispatcher is dispatcher
    assert initial._runtime is runtime and initial._sessions is app.state.session_service
    assert initial._runs is app.state.test_run_service and initial._cases is app.state.test_case_service
    assert initial._store is app.state.store
    assert initial._admission._runs is app.state.test_run_store
    assert initial._admission._cases is app.state.test_case_store
    assert initial._admission._tasks is app.state.agent_task_store
    if not configured:
        assert initial._loader is None, "default initial composition must not infer a policy"
    else:
        from src.core.config import get_settings

        policy = get_settings().deep_agents.controlled_case_submission_policy
        loader = initial._loader
        assert policy is not None and loader is not None
        assert loader.runtime_kind == "langgraph" and loader.mode_keys == frozenset({"code_review"})
        assert {key: getattr(loader, key) for key in type(policy).model_fields} == policy.model_dump()
        assert loader.release_reference == app.state.framework_worker_capabilities.release_reference
        assert dispatcher._framework_submission_loader is None, "case policy cannot install a message loader"
    assert continuation._tasks is runtime._settlements._tasks is executor._tasks is app.state.agent_task_store
    executor.require_execution_available()
    assert runtime._runtime._deep_agent_governed_tools_enabled
    assert runtime._runtime._tool_governance_service is not None
    assert executor._framework_capabilities is None, "main must use each delivery's explicit capabilities"
    recovery = dispatcher._controlled_case_settlements
    factory = recovery._controlled_case_reader_factory
    assert factory is not None, "main omitted a delivery-scoped historical result reader"
    first = dispatcher._framework_capabilities or FrameworkWorkerCapabilities.from_artifact(deepagents_available=True)
    second = replace(first, controlled_case_checkpoint_max_version=7)
    readers = [factory(capabilities=caps) for caps in (first, second)]
    assert readers[0] is not readers[1]
    for caps, reader in zip((first, second), readers):
        assert isinstance(reader, ControlledCaseResultReader)
        assert reader._tasks is executor._tasks and reader._approval_continuations is continuation
        assert reader._capabilities is caps
    writer_values = list(case_writers(first).values())
    if execution:
        assert all(writer_values), "explicit execution profile omitted an implemented formal capability"
    else:
        assert all(not value for value in writer_values), "default composition enabled a formal writer"
    return dict(continuation_installed=True, original_repark_installed=True, same_task_store=True,
        delivery_scoped_readers=True, executor_default_capabilities_unset=True, all_formal_writers_off=not any(writer_values),
        checkpoint_model_policy_and_governance_installed=True, formal_http_submission_shares_original_ports=True,
        formal_initial_shares_original_stores_and_runtime=True, initial_policy_unconfigured=not configured,
        explicit_initial_policy_captured=configured, explicit_case_execution_enabled=all(writer_values))


async def probe(mode, *, configured=False, execution=False):
    from src.main import app

    if mode == "lifespan":
        async with app.router.lifespan_context(app):
            result = inspect_ports(app, configured=configured, execution=execution)
    elif mode == "cli":
        from src.cli.run_agent_v2_worker import _run

        await _run(once=True, worker_id="e2432-real-cli-composition")
        result = inspect_ports(app, configured=configured, execution=execution)
        assert app.state.agent_task_dispatcher._framework_capabilities is not None
    else:
        raise ValueError("Unknown real composition probe")
    print(json.dumps(dict(mode=mode, scope="actual production providers and lifespan; no approval execution or E4", **result)))


if __name__ == "__main__":
    asyncio.run(probe(sys.argv[1], configured=len(sys.argv) > 2 and sys.argv[2] == "configured",
        execution="execution" in sys.argv[2:]))
