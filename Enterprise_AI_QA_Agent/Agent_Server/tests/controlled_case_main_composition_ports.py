"""Inspect actual main/CLI lifespan ports without replacing production providers."""
import asyncio
from dataclasses import fields, replace
import json
import sys


def inspect_ports(app):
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
    assert all(not getattr(first, field.name) for field in fields(first)
        if field.name.startswith("controlled_case") and field.name.endswith("_available"))
    return dict(continuation_installed=True, original_repark_installed=True, same_task_store=True,
        delivery_scoped_readers=True, executor_default_capabilities_unset=True, all_formal_writers_off=True,
        checkpoint_model_policy_and_governance_installed=True, formal_http_submission_shares_original_ports=True)


async def probe(mode):
    from src.main import app

    if mode == "lifespan":
        async with app.router.lifespan_context(app):
            result = inspect_ports(app)
    elif mode == "cli":
        from src.cli.run_agent_v2_worker import _run

        await _run(once=True, worker_id="e2432-real-cli-composition")
        result = inspect_ports(app)
        assert app.state.agent_task_dispatcher._framework_capabilities is not None
    else:
        raise ValueError("Unknown real composition probe")
    print(json.dumps(dict(mode=mode, scope="actual production providers and lifespan; no approval execution or E4", **result)))


if __name__ == "__main__":
    asyncio.run(probe(sys.argv[1]))
