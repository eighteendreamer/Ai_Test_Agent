"""Shared failure semantics for API campaign checkpoint callbacks."""
from __future__ import annotations

import logging
from typing import Callable

from src.modes.api_testing_mode.campaign_state import ApiTestTask


logger = logging.getLogger("uvicorn.error.api_testing_mode.checkpoint")
CheckpointCallback = Callable[[str, ApiTestTask, list[ApiTestTask]], None]


class ApiCampaignCheckpointError(RuntimeError):
    """The campaign could not record the state required before safe progress."""


def emit_campaign_checkpoint(
    callback: CheckpointCallback | None,
    event_type: str,
    task: ApiTestTask,
    tasks: list[ApiTestTask],
    *,
    coordinator: str,
) -> None:
    if callback is None:
        return
    try:
        callback(event_type, task, tasks)
    except Exception as exc:
        logger.error("api_campaign_checkpoint_persist_failed", extra={
            "coordinator": coordinator,
            "event_type": event_type,
            "task_id": task.task_id,
            "error_type": type(exc).__name__,
        })
        raise ApiCampaignCheckpointError(
            f"API campaign checkpoint callback failed for {coordinator} task "
            f"{task.task_id} event {event_type} ({type(exc).__name__})."
        ) from None
