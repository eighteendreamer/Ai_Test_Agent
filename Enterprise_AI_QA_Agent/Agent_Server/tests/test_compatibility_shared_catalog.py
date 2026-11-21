"""Original catalog methods in real cold processes, without clocks or leases."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
from types import SimpleNamespace

import pytest

from tests.test_compatibility_dispatch_identity import dispatch


SERVER = Path(__file__).resolve().parents[1]
CHILD = """
import asyncio,json,os,sys
from pathlib import Path
from types import SimpleNamespace
from src.application.compatibility.runner_service import CompatibilityRunnerService
from src.modes.compatibility_testing_mode.contracts import CompatibilityDispatchPlan
from src.schemas.compatibility_runner import CompatibilityRunnerRegistrationRequest,CompatibilityRunnerTaskReportRequest
from tests.test_compatibility_runner_persistence import settings_for
async def main():
 settings=settings_for(Path(sys.argv[1]))
 settings.orchestration=SimpleNamespace(compatibility_runner_catalog_mode=sys.argv[2],
  compatibility_runner_heartbeat_timeout_seconds=120,compatibility_runner_max_automatic_retries=3)
 service=CompatibilityRunnerService(settings=settings)
 print(json.dumps({"pid":os.getpid(),"ready":True}),flush=True)
 for line in sys.stdin:
  request=json.loads(line)
  try:
   action=request["action"]
   if action=="enqueue":
    value=await service.enqueue_dispatch_plan(CompatibilityDispatchPlan.model_validate(request["plan"]))
   elif action=="snapshot":
    value=await service.read_dispatch_snapshot(request["dispatch_id"])
   elif action=="register":
    value=await service.register_runner(CompatibilityRunnerRegistrationRequest(runner_id=request["runner_id"],
      capabilities=["local_browser"],max_parallel=2))
   elif action=="poll":
    value=await service.poll_tasks(request["runner_id"],limit=2)
   elif action=="report":
    value=await service.report_task(request["runner_id"],request["task_id"],
     CompatibilityRunnerTaskReportRequest.model_validate(request["payload"]))
   elif action=="hold":
    async with service._lock:
     print(json.dumps({"value":"holding"}),flush=True)
     await asyncio.Future()
   else:
    raise ValueError("Unknown owned test command")
   result={"value":[row.model_dump(mode="json") for row in value] if isinstance(value,list)
     else value.model_dump(mode="json")}
  except Exception as exc:
   result={"error_type":type(exc).__name__,"error":str(exc)}
  print(json.dumps(result),flush=True)
asyncio.run(main())
"""


@asynccontextmanager
async def catalog_process(tmp_path, name, *, mode="shared_local"):
    with (tmp_path / (name + ".stderr")).open("xb") as error, \
            (tmp_path / (name + ".responses.jsonl")).open("x", encoding="utf-8") as observations:
        process = await asyncio.create_subprocess_exec(sys.executable, "-X", "utf8", "-u", "-c",
            CHILD, str(tmp_path), mode, cwd=SERVER, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=error)
        async def receive():
            raw = await asyncio.wait_for(process.stdout.readline(), timeout=20)
            assert raw, (await process.wait(), (tmp_path / (name + ".stderr")).read_text())
            observations.write(raw.decode("utf-8"))
            observations.flush()
            return json.loads(raw)
        try:
            ready = await receive()
            assert ready == {"pid": process.pid, "ready": True} and process.pid != os.getpid()
            async def call(action, **payload):
                process.stdin.write((json.dumps({"action": action, **payload}) + "\n").encode())
                await process.stdin.drain()
                result = await receive()
                assert "error_type" not in result, result
                return result["value"]
            yield process, call
        finally:
            if process.returncode is None:
                process.stdin.close()
                try:
                    await asyncio.wait_for(process.wait(), timeout=10)
                except TimeoutError:
                    process.kill()
                    await process.wait()


@pytest.mark.asyncio
async def test_warm_worker_and_api_share_original_dispatch_without_overwriting_other_writes(tmp_path):
    first = dispatch()
    second = dispatch()
    second.dispatch_id = "second-dispatch"
    for task in second.tasks:
        task.task_id = "second-" + task.task_id
    async with catalog_process(tmp_path, "worker") as (worker, work), \
            catalog_process(tmp_path, "api") as (api, serve):
        assert worker.pid != api.pid
        enqueued = await work("enqueue", plan=first.model_dump(mode="json"))
        assert await serve("snapshot", dispatch_id=first.dispatch_id) == enqueued
        await serve("enqueue", plan=second.model_dump(mode="json"))
        assert await work("snapshot", dispatch_id=second.dispatch_id)
        reused = await work("enqueue", plan=first.model_dump(mode="json"))
        assert reused == enqueued
        assert await serve("snapshot", dispatch_id=first.dispatch_id) == enqueued
    raw = json.loads((tmp_path / "data/compatibility/runner_state.json").read_text())
    assert {row["task_id"] for row in raw["tasks"]} == {
        task.task_id for plan in (first, second) for task in plan.tasks}


@pytest.mark.asyncio
async def test_second_live_service_does_not_treat_an_active_runner_assignment_as_a_restart(tmp_path):
    plan = dispatch()
    async with catalog_process(tmp_path, "api") as (_, serve):
        await serve("register", runner_id="original-runner")
        await serve("enqueue", plan=plan.model_dump(mode="json"))
        assignment = await serve("poll", runner_id="original-runner")
        assert len(assignment["tasks"]) == 2
        assert all(row["status"] == "assigned" for row in assignment["tasks"])
        before = (tmp_path / "data/compatibility/runner_state.json").read_bytes()
        async with catalog_process(tmp_path, "worker") as (_, work):
            assert await work("snapshot", dispatch_id=plan.dispatch_id) == assignment["tasks"]
            assert (tmp_path / "data/compatibility/runner_state.json").read_bytes() == before
        assert await serve("snapshot", dispatch_id=plan.dispatch_id) == assignment["tasks"]


@pytest.mark.asyncio
async def test_two_live_writers_preserve_both_original_dispatches(tmp_path):
    async with catalog_process(tmp_path, "one") as (_, one), catalog_process(tmp_path, "two") as (_, two):
        plans = []
        for index in (1, 2):
            plan = dispatch()
            plan.dispatch_id = "dispatch-" + str(index)
            for task in plan.tasks:
                task.task_id = str(index) + "-" + task.task_id
            plans.append(plan)
        await asyncio.gather(one("enqueue", plan=plans[0].model_dump(mode="json")),
            two("enqueue", plan=plans[1].model_dump(mode="json")))
        for plan in plans:
            assert len(await one("snapshot", dispatch_id=plan.dispatch_id)) == 2
            assert len(await two("snapshot", dispatch_id=plan.dispatch_id)) == 2


@pytest.mark.asyncio
async def test_warm_worker_reads_original_runner_reports_and_exact_duplicate_receipts(tmp_path):
    plan = dispatch()
    async with catalog_process(tmp_path, "worker") as (_, work), \
            catalog_process(tmp_path, "api") as (_, serve):
        await serve("register", runner_id="original-runner")
        await work("enqueue", plan=plan.model_dump(mode="json"))
        assignment = await serve("poll", runner_id="original-runner")
        assert len(assignment["tasks"]) == 2
        for row in assignment["tasks"]:
            payload = {"assignment_id": row["metadata"]["assignment_id"], "status": "completed",
                "result": {"summary": "Original controlled delivery", "passed": True}}
            reported = await serve("report", runner_id="original-runner", task_id=row["task_id"], payload=payload)
            assert reported["status"] == "completed"
            current = await work("snapshot", dispatch_id=plan.dispatch_id)
            observed, = [task for task in current if task["task_id"] == row["task_id"]]
            assert observed == reported and observed["metadata"]["report_receipt_sha256"]
            before = (tmp_path / "data/compatibility/runner_state.json").read_bytes()
            assert await serve("report", runner_id="original-runner", task_id=row["task_id"], payload=payload) == reported
            assert (tmp_path / "data/compatibility/runner_state.json").read_bytes() == before
        assert all(task["status"] == "completed" for task in await work("snapshot", dispatch_id=plan.dispatch_id))


def test_shared_catalog_requires_explicit_configuration_and_preserves_default():
    from src.core.config import OrchestrConfig

    assert OrchestrConfig().compatibility_runner_catalog_mode == "single_process"
    assert OrchestrConfig(compatibility_runner_catalog_mode="shared_local").compatibility_runner_catalog_mode == "shared_local"
    with pytest.raises(ValueError):
        OrchestrConfig(compatibility_runner_catalog_mode="shared_network")


def shared_settings(tmp_path):
    from tests.test_compatibility_runner_persistence import settings_for
    settings = settings_for(tmp_path)
    settings.orchestration = SimpleNamespace(compatibility_runner_catalog_mode="shared_local")
    return settings


@pytest.mark.asyncio
async def test_process_kill_releases_catalog_lock_without_rewriting_committed_json(tmp_path):
    plan = dispatch()
    async with catalog_process(tmp_path, "owner") as (owner, original), \
            catalog_process(tmp_path, "reader") as (_, reader):
        expected = await original("enqueue", plan=plan.model_dump(mode="json"))
        before = (tmp_path / "data/compatibility/runner_state.json").read_bytes()
        assert await original("hold") == "holding"
        pending = asyncio.create_task(reader("snapshot", dispatch_id=plan.dispatch_id))
        await asyncio.sleep(.1)
        try:
            assert not pending.done(), "A second process entered the catalog while its owner held the lock"
        finally:
            owner.kill()
            await owner.wait()
        assert await pending == expected
        assert (tmp_path / "data/compatibility/runner_state.json").read_bytes() == before


@pytest.mark.asyncio
@pytest.mark.parametrize("cancellations", [1, 2])
async def test_cancelled_lock_wait_does_not_block_loop_or_leak_ownership(tmp_path, cancellations):
    from src.application.compatibility.runner_service import CompatibilityRunnerService

    service = CompatibilityRunnerService(settings=shared_settings(tmp_path))
    path = tmp_path / "data/compatibility/runner_state.lock.sqlite3"
    with sqlite3.connect(path) as owner:
        owner.execute("BEGIN EXCLUSIVE")
        pending = asyncio.create_task(service.read_dispatch_snapshot("missing"))
        await asyncio.sleep(.1)
        assert not pending.done()
        pending.cancel()
        if cancellations == 2:
            await asyncio.sleep(.05)
            pending.cancel()
        owner.rollback()
        with pytest.raises(asyncio.CancelledError):
            await pending
    assert await asyncio.wait_for(service.read_dispatch_snapshot("missing"), timeout=2) == []


@pytest.mark.asyncio
async def test_shared_reader_preserves_corrupt_original_instead_of_overwriting_it(tmp_path):
    from src.application.compatibility.runner_service import CompatibilityRunnerService, CompatibilityRunnerStateError

    service = CompatibilityRunnerService(settings=shared_settings(tmp_path))
    await service.enqueue_dispatch_plan(dispatch())
    path = tmp_path / "data/compatibility/runner_state.json"
    path.write_text('{"private_invalid_original"', encoding="utf-8")
    with pytest.raises(CompatibilityRunnerStateError):
        await service.read_dispatch_snapshot("fixed-dispatch")
    assert path.read_text() == '{"private_invalid_original"'


@pytest.mark.asyncio
async def test_disappeared_observed_catalog_cannot_be_replaced_with_stale_memory(tmp_path):
    from src.application.compatibility.runner_service import CompatibilityRunnerService, CompatibilityRunnerStateError

    service = CompatibilityRunnerService(settings=shared_settings(tmp_path))
    await service.enqueue_dispatch_plan(dispatch())
    path = tmp_path / "data/compatibility/runner_state.json"
    saved = path.with_suffix(".retained.json")
    path.rename(saved)

    with pytest.raises(CompatibilityRunnerStateError, match="unavailable"):
        await service.enqueue_dispatch_plan(dispatch())

    assert not path.exists() and json.loads(saved.read_text())["tasks"]


@pytest.mark.asyncio
async def test_shared_failed_json_commit_rolls_back_then_releases_process_lock(tmp_path, monkeypatch):
    from src.application.compatibility.runner_service import CompatibilityRunnerService, CompatibilityRunnerStateError
    from src.schemas.compatibility_runner import CompatibilityRunnerRegistrationRequest

    settings = shared_settings(tmp_path)
    service = CompatibilityRunnerService(settings=settings)
    await service.enqueue_dispatch_plan(dispatch())
    before = service._state_path.read_bytes()
    original = Path.replace
    def fail_owned_temp(path, destination):
        if path == service._state_path.with_suffix(".tmp"):
            raise OSError("private owned disk failure")
        return original(path, destination)
    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "replace", fail_owned_temp)
        with pytest.raises(CompatibilityRunnerStateError):
            await service.register_runner(CompatibilityRunnerRegistrationRequest(runner_id="not-committed"))
    assert service._runners == {} and service._state_path.read_bytes() == before
    other = CompatibilityRunnerService(settings=settings)
    assert len(await asyncio.wait_for(other.read_dispatch_snapshot("fixed-dispatch"), timeout=2)) == 2
    await other.register_runner(CompatibilityRunnerRegistrationRequest(runner_id="committed"))
    assert [row.runner_id for row in await service.list_runners()] == ["committed"]
