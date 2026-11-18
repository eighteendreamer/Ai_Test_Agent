"""Light spawn target for the original PostgreSQL SessionEventSink/SSE test."""


def publish_session_events(settings, session_id):
    # As with framework_worker_diagnostics, spawn resolves this module before
    # calling the function. Keep parent pytest, RuntimeService and all model
    # fixture imports out of this child's startup path.
    import asyncio
    from datetime import datetime, timezone

    from src.runtime.postgres_session_store import PostgresSessionStore
    from src.runtime.session_event_sink import SessionEventSink
    from src.schemas.session import ExecutionEvent

    async def run():
        store = PostgresSessionStore(settings)

        async def execute(*, event_queue):
            for number in range(3):
                event_queue.put_nowait(ExecutionEvent(
                    id=f"{session_id}-e{number}", type="test.event", session_id=session_id,
                    timestamp=datetime.now(timezone.utc), payload={"number": number}))
                await asyncio.sleep(.01)

        await SessionEventSink(store, session_id, capacity=10, fence={}).run(execute)

    asyncio.run(run())
