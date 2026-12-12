"""Deterministic Deep Agents output projection, shared with read-only native reads.

Inputs must already be obtained and verified through their original ports.
This module performs no I/O and grants no execution/recovery authority. Native
messages remain lossless; normalized messages are display-only. Stage and raw
callback facts must be supplied, never inferred from the last assistant text.
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from src.application.deep_agents.framework_transcript import serialize_messages
from src.schemas.framework_approval import NativeToolInterrupt
from src.schemas.framework_cognitive_result import FrameworkCognitiveResult, require_structured_output_version
from src.schemas.framework_summary import capture_native_summary_coverage, require_summary_coverage_version


class DeepAgentRuntimeError(RuntimeError):
    """A boundary error raised by the optional Deep Agents harness."""


@dataclass(frozen=True)
class DeepAgentRuntimeResult:
    output_text: str
    metadata: dict[str, Any] = field(default_factory=dict)
    messages: list[dict[str, Any]] = field(default_factory=list)
    framework_messages: list[dict[str, Any]] = field(default_factory=list)
    todos: list[dict[str, str]] = field(default_factory=list)
    subagent_events: list[dict[str, Any]] = field(default_factory=list)
    interrupts: list[dict[str, Any]] = field(default_factory=list)
    native_interrupts: list[NativeToolInterrupt] = field(default_factory=list)
    native_checkpoint_timestamp: str | None = None


def project_deep_agent_result(
    values: dict[str, Any],
    *,
    stage: str,
    subagent_events: list[dict[str, Any]],
    native_interrupts: list[NativeToolInterrupt] | None = None,
    native_terminal: dict[str, Any] | None = None,
    native_pause: dict[str, Any] | None = None,
    native_checkpoint_timestamp: str | None = None,
    root_model_budget: dict[str, Any] | None = None,
    structured_output_version: int | None = None,
    summary_coverage_version: int | None = None,
    summary_values: dict[str, Any] | None = None,
) -> DeepAgentRuntimeResult:
    """Project verified invocation/native values using one existing rule set.

    No clock, generated identity, model, tool, graph or application finalizer is
    consulted. A terminal proof is only carried through, not authenticated here.
    Raw callback facts and original stage are required separate inputs because
    checkpoints need not contain them. This is NOT a complete RuntimeTurnResult
    projector or permission to resume a Turn without its original result asset.

    Older inputs retain their nonempty-assistant contract. Only an explicitly
    selected, validated cognitive result permits text-free completion; neither
    arbitrary metadata nor a tool artifact selects that contract.
    """
    raw_messages = values.get("messages")
    messages = _normalize_messages(raw_messages)
    raw_interrupts = list(values.get("__interrupt__", []) or [])
    interrupts = [{"id": item.id, "value": item.value} for item in raw_interrupts]
    if native_pause is not None and native_pause.get("schema_version") == 2:
        from src.schemas.framework_approval import approval_value_hash
        from src.schemas.framework_graph_input import FrameworkNativePause

        pause = FrameworkNativePause.model_validate(native_pause)
        pending = sorted(native_interrupts or [], key=lambda item: item.interrupt_id)
        if (not pending or {item["id"] for item in interrupts} != {item.interrupt_id for item in pending}
            or pause.resume_value["interrupts_sha256"] != approval_value_hash([item.model_dump(mode="json") for item in pending])):
            raise DeepAgentRuntimeError("Approval checkpoint pause projection differs from its native batch.")
    elif native_pause is not None:
        if (len(interrupts) != 1 or not isinstance(interrupts[0]["value"], dict)
            or interrupts[0]["id"] != native_pause.get("interrupt_id")
            or interrupts[0]["value"].get("protocol") != native_pause.get("protocol")):
            raise DeepAgentRuntimeError("Framework pause projection differs from its native interrupt.")
        if native_pause.get("schema_version") == 3:
            from src.schemas.framework_graph_input import FrameworkNativePause

            pause = FrameworkNativePause.model_validate(native_pause)
            if native_interrupts or interrupts[0]["value"] != {"protocol": pause.protocol, "schema_version": 1,
                "turn_id": pause.turn_id, "boundary": pause.boundary, "reason": pause.reason}:
                raise DeepAgentRuntimeError("Framework subagent pause differs from its native interrupt.")
        interrupts = []
    if (interrupts or native_pause is not None) and native_terminal is not None:
        raise DeepAgentRuntimeError("An interrupted result cannot also carry native terminal evidence.")
    require_structured_output_version(structured_output_version)
    require_summary_coverage_version(summary_coverage_version)
    summary_metadata = {}
    if summary_coverage_version is not None and not interrupts and native_pause is None:
        summary_metadata = {"summary_coverage_version": summary_coverage_version,
            "native_summary_coverage": capture_native_summary_coverage(summary_values if summary_values is not None else values)}
    structured = None
    if not interrupts and native_pause is None:
        if structured_output_version is not None:
            try:
                structured = FrameworkCognitiveResult.model_validate(values.get("structured_response"))
            except ValueError as exc:
                raise DeepAgentRuntimeError("Deep Agents returned no valid cognitive structured result.") from exc
        elif values.get("structured_response") is not None:
            raise DeepAgentRuntimeError("Deep Agents returned an unselected structured result.")
    output_text = "" if interrupts or native_pause is not None else _last_assistant_text(messages)
    if not output_text and not interrupts and native_pause is None and structured is None:
        raise DeepAgentRuntimeError("Deep Agents execution returned no assistant message.")
    return DeepAgentRuntimeResult(
        output_text=output_text,
        metadata={"harness": "deepagents", "stage": stage, "message_count": len(messages),
            **summary_metadata,
            **({"native_pause": deepcopy(native_pause)} if native_pause is not None else {}),
            **({"root_model_budget": deepcopy(root_model_budget)} if root_model_budget is not None else {}),
            **({"structured_output_version": structured_output_version, "structured_result": structured.model_dump(mode="json")}
                if structured is not None else {}),
            **({"native_terminal": deepcopy(native_terminal)} if native_terminal is not None else {})},
        messages=deepcopy(messages),
        framework_messages=deepcopy(serialize_messages(raw_messages)),
        todos=_normalize_todos(values.get("todos")),
        subagent_events=deepcopy(subagent_events),
        interrupts=deepcopy(interrupts),
        native_interrupts=deepcopy(native_interrupts or []),
        native_checkpoint_timestamp=native_checkpoint_timestamp,
    )


def _normalize_messages(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    normalized: list[dict[str, Any]] = []
    for message in value:
        if isinstance(message, dict):
            normalized.append(message)
            continue
        role = str(getattr(message, "type", "") or "")
        content = getattr(message, "content", "")
        item = {"role": {"ai": "assistant", "human": "user"}.get(role, role), "content": content}
        if getattr(message, "tool_calls", None):
            item["tool_calls"] = list(message.tool_calls)
        if getattr(message, "tool_call_id", None):
            item["tool_call_id"] = message.tool_call_id
            item["name"] = getattr(message, "name", None)
        normalized.append(item)
    return normalized


def _normalize_todos(value: Any) -> list[dict[str, str]]:
    if not isinstance(value, list):
        return []
    normalized: list[dict[str, str]] = []
    for item in value:
        if not isinstance(item, dict):
            continue
        content = str(item.get("content") or "").strip()
        status = str(item.get("status") or "").strip()
        if content and status in {"pending", "in_progress", "completed"}:
            normalized.append({"content": content, "status": status})
    return normalized


def _last_assistant_text(messages: list[dict[str, Any]]) -> str:
    for message in reversed(messages):
        role = str(message.get("role") or message.get("type") or "").lower()
        if role in {"user", "human"}:
            return ""  # Historical assistants cannot answer a later user input.
        if role not in {"assistant", "ai"}:
            continue
        content = message.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
        if isinstance(content, list):
            text = "\n".join(
                str(item.get("text") or item.get("content") or "").strip()
                for item in content
                if isinstance(item, dict) and (item.get("text") or item.get("content"))
            ).strip()
            if text:
                return text
        return ""  # The latest assistant's empty result cannot reuse older text.
    return ""
