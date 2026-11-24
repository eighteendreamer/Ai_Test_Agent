"""Shared fail-closed handling for persisted domain-mode state."""
from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, TypeVar

from pydantic import BaseModel

logger = logging.getLogger(__name__)

_State = TypeVar("_State", bound=BaseModel)


class ModeStateRecoveryRequired(RuntimeError):
    """Persisted mode state is present but cannot safely be resumed."""

    reason_code = "persisted_state_invalid"

    def __init__(self, mode_key: str, state_key: str) -> None:
        self.mode_key = mode_key
        self.state_key = state_key
        super().__init__(self.reason_code)


def restore_mode_state(
    context: Any,
    *,
    mode_key: str,
    state_key: str,
    state_type: type[_State],
    default_factory: Callable[[], _State],
) -> _State:
    """Create initial state only when no persisted state exists.

    Invalid persisted data is ambiguous: its prior external effects may already
    have happened. Preserve it for reconciliation instead of starting a new
    execution from an empty state.
    """
    bundle = getattr(context, "context_bundle", None)
    if bundle is None:
        return default_factory()
    if not isinstance(bundle, dict):
        _raise_recovery_required(
            context,
            mode_key=mode_key,
            state_key=state_key,
            error_type="invalid_context_bundle_shape",
        )
    if state_key not in bundle:
        return default_factory()

    raw = bundle[state_key]
    if not isinstance(raw, dict):
        _raise_recovery_required(
            context,
            mode_key=mode_key,
            state_key=state_key,
            error_type="invalid_state_shape",
        )

    try:
        return state_type.model_validate(raw)
    except Exception as exc:
        _raise_recovery_required(
            context,
            mode_key=mode_key,
            state_key=state_key,
            error_type=type(exc).__name__,
        )


def mode_state_recovery_output(error: ModeStateRecoveryRequired) -> dict[str, Any]:
    return {
        "status": "recovery_required",
        "ok": False,
        "phase": "recovery_required",
        "mode_key": error.mode_key,
        "reason_code": error.reason_code,
        "summary": "持久化的模式状态无法解析，已停止自动执行；先前操作的结果需要核对。",
    }


def _raise_recovery_required(
    context: Any,
    *,
    mode_key: str,
    state_key: str,
    error_type: str,
) -> None:
    logger.error(
        "mode_state_restore_rejected",
        extra={
            "mode_key": mode_key,
            "state_key": state_key,
            "session_id": str(getattr(context, "session_id", "") or ""),
            "turn_id": str(getattr(context, "turn_id", "") or ""),
            "error_type": error_type,
        },
    )
    raise ModeStateRecoveryRequired(mode_key, state_key) from None
