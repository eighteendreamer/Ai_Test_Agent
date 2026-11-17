"""One bounded stage under the original Runner, SDK policy and execution owner."""
import asyncio
from time import perf_counter

from .ai_stream_metrics import summarize_ai_stream_batch


async def execute_ai_stream_stage(stage, invoke, *, task_prefix, capture_timings=False):
    # Counterparts: original finite waves and TestRun's FIRST_COMPLETED ownership
    # pattern. Only the explicit duration policy refills a free slot immediately.
    started, next_index = perf_counter(), 0
    deadline = started + stage.duration_seconds if stage.duration_seconds is not None else None
    pending, returned = {}, {}
    timings = {}
    status, reason = "completed", None

    async def timed_invoke(index):
        began = (perf_counter() - started) * 1000
        value = await invoke(index)
        timings[index] = {"sample_id": value["sample_id"], "started_ms": began,
            "completed_ms": (perf_counter() - started) * 1000}
        return value

    def collect(tasks):
        nonlocal status, reason
        values = []
        for task in sorted(tasks, key=lambda task: pending[task]):
            index = pending.pop(task)
            returned[index] = value = task.result()
            values.append(value)
        if values and summarize_ai_stream_batch({"schema_version": 1,
                "observation_window_ms": (perf_counter() - started) * 1000, "samples": values})["status"] != "complete":
            status, reason = "stopped", "sample_unconfirmed"

    try:
        while True:
            if deadline is not None:
                if perf_counter() >= deadline:
                    reason = "duration_elapsed"
                    break
                if next_index == stage.requests and len(pending) < stage.concurrency:
                    status, reason = "stopped", "request_limit_reached"
                    break
            elif next_index == stage.requests and not pending:
                break
            if deadline is not None or not pending:
                for _ in range(min(stage.concurrency - len(pending), stage.requests - next_index)):
                    task = asyncio.create_task(timed_invoke(next_index) if capture_timings else invoke(next_index),
                        name=f"{task_prefix}:{next_index}")
                    pending[task] = next_index
                    next_index += 1
            done, _ = await asyncio.wait(pending,
                timeout=max(0, deadline - perf_counter()) if deadline is not None else None,
                return_when=asyncio.FIRST_COMPLETED if deadline is not None else asyncio.ALL_COMPLETED)
            collect(done)
            if status == "stopped":
                break
        if pending:
            await asyncio.gather(*pending)
            collect(set(pending))
    finally:
        # Explicit cancellation drains every original SDK settlement before the
        # caller releases its existing Runner semaphore. No new send or retry.
        for task in pending:
            if not task.done():
                task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
    values = [returned[index] for index in sorted(returned)]
    window = (perf_counter() - started) * 1000
    summary = summarize_ai_stream_batch({"schema_version": 1, "observation_window_ms": window, "samples": values})
    if summary["status"] != "complete":
        status, reason = "stopped", "sample_unconfirmed"
    result = {"concurrency": stage.concurrency, "planned_requests": stage.requests,
        "attempted_requests": len(values), "status": status, "observation_window_ms": window, "ai_stream": summary}
    if stage.duration_seconds is not None:
        result.update(duration_seconds=stage.duration_seconds, termination_reason=reason)
    if capture_timings:
        result["sample_timings"] = [timings[index] for index in sorted(timings)]
    return values, result
