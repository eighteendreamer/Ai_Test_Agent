"""A committed planning terminal must not be mistaken for a live lease loss."""
import asyncio

import pytest

from src.runtime.planning_task_handler import PlanningTaskHandler
from src.runtime.store import ContinuationLeaseLostError
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.case_planning_task import CasePlanningTaskRequest
from src.schemas.project import ProjectCreateRequest
from test_case_planning import active_case, finish, item
from test_case_planning_tasks import delivery, expire, live, tasks_environment


@pytest.mark.asyncio
@live
@pytest.mark.parametrize("failed", [False, True], ids=["planned", "failed"])
async def test_committed_terminal_ack_wait_has_no_live_heartbeat(tmp_path, monkeypatch, failed):
    async with tasks_environment(tmp_path) as env:
        project = await env.projects.create(ProjectCreateRequest(project_key="terminal-heartbeat", name="终态回执边界"))
        target = await active_case(env, project, "target", {"objective": "固定目标"})
        env.model.replies = [RuntimeError("controlled planning failure") if failed else lambda c: finish(item(c, "target"))]
        task = await env.tasks.submit(project.id, CasePlanningTaskRequest(creation_key="terminal", objective="验证终态回执",
            candidate_case_ids=[target.case.id]))
        original_finish, original_heartbeat = env.jobs.finish, env.jobs.heartbeat
        committed, late_heartbeats, originals = asyncio.Event(), [], []

        async def delayed_receipt(claim, checkpoint):
            saved = await original_finish(claim, checkpoint)
            originals.append((saved, await env.store.get(project.id, saved.plan_id)))
            committed.set()
            # Keep the real 30-second lease and ordinary 10-second interval.
            # Only the Python return is delayed after the actual PG commit.
            await asyncio.sleep(env.jobs.lease_seconds / 3 + .25)
            return saved

        async def heartbeat(claim):
            if committed.is_set():
                late_heartbeats.append(claim.attempt_id)
            return await original_heartbeat(claim)

        monkeypatch.setattr(env.jobs, "finish", delayed_receipt)
        monkeypatch.setattr(env.jobs, "heartbeat", heartbeat)
        error = None
        try:
            await PlanningTaskHandler(env.service, env.jobs, worker_id="terminal-owner")(delivery(task))
        except Exception as exc:
            error = exc
        saved, plan = originals[0]
        assert saved.status == ("failed" if failed else "completed")
        assert saved.phase == "finished" and saved.completed_at is not None
        assert await env.jobs.get(project.id, task.id) == saved
        assert await env.store.get(project.id, saved.plan_id) == plan
        assert len(env.model.requests) == 1
        assert error is None, f"Committed {saved.status} was misreported as {type(error).__name__}"
        assert not late_heartbeats
        await PlanningTaskHandler(env.service, env.jobs, worker_id="terminal-redelivery")(delivery(task))
        assert len(env.model.requests) == 1 and await env.jobs.get(project.id, task.id) == saved


@pytest.mark.asyncio
@live
@pytest.mark.parametrize("lose_lease", [False, True])
async def test_terminal_commit_waits_for_original_inflight_renewal(tmp_path, monkeypatch, lose_lease):
    from src.application.test_cases.planning_workflow import CasePlanningWorkflow

    async with tasks_environment(tmp_path) as env:
        project = await env.projects.create(ProjectCreateRequest(project_key="drain-heartbeat", name="终态前收拢心跳"))
        target = await active_case(env, project, "target", {"objective": "固定目标"})
        entered, release, workflow_finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        original_run = CasePlanningWorkflow.run
        original_heartbeat, original_finish = env.jobs.heartbeat, env.jobs.finish
        finish_calls = []

        async def response(context):
            await entered.wait()
            return finish(item(context, "target"))

        async def heartbeat(claim):
            entered.set()
            await release.wait()
            return await original_heartbeat(claim)

        async def run(*args, **kwargs):
            checkpoint = await original_run(*args, **kwargs)
            workflow_finished.set()
            return checkpoint

        async def final_commit(*args, **kwargs):
            finish_calls.append(True)
            return await original_finish(*args, **kwargs)

        monkeypatch.setattr(env.jobs, "heartbeat", heartbeat)
        monkeypatch.setattr(env.jobs, "finish", final_commit)
        monkeypatch.setattr(CasePlanningWorkflow, "run", run)
        env.model.replies = [response]
        task = await env.tasks.submit(project.id, CasePlanningTaskRequest(creation_key="drain", objective="验证在途续租",
            candidate_case_ids=[target.case.id]))
        running = asyncio.create_task(PlanningTaskHandler(env.service, env.jobs, worker_id="draining-owner")(delivery(task)))
        try:
            await asyncio.wait_for(workflow_finished.wait(), 20)
            await asyncio.sleep(.05)
            assert not finish_calls, "Terminal commit raced an unresolved original heartbeat"
            current = await env.jobs.get(project.id, task.id)
            assert current.status == "running" and current.phase == "response" and current.plan_id is None
            if lose_lease:
                expire(env, task)
            release.set()
            if lose_lease:
                with pytest.raises(ContinuationLeaseLostError):
                    await running
                retained = await env.jobs.get(project.id, task.id)
                assert not finish_calls and retained.status == "running" and retained.plan_id is None
                # The original response was checkpointed; a new owner consumes
                # that response, without resetting rounds or calling the model.
                await PlanningTaskHandler(env.service, env.jobs, worker_id="replacement-owner")(delivery(task))
            else:
                await running
            completed = await env.jobs.get(project.id, task.id)
            assert completed.status == "completed" and len(env.model.requests) == 1
            assert completed.attempt_no == (2 if lose_lease else 1)
            with postgres_connect(env.settings) as conn, conn.cursor() as cur:
                cur.execute(f"SELECT lease_token,worker_id,lease_expires_at FROM {env.jobs._table} WHERE id=%s", (task.id,))
                assert all(value is None for value in cur.fetchone().values())
        finally:
            release.set()
            if not running.done():
                running.cancel()
            await asyncio.gather(running, return_exceptions=True)
