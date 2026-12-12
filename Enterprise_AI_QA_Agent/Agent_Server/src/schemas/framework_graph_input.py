"""Immutable input supplied to a persisted Deep Agents graph invocation.

No upstream counterpart (checked: LangGraph checkpoints, Deep Agents runtime
adapter, plan v3 §3/§5.1): a checkpoint records graph state after admission,
while the application must retain the exact initial input it authorized.
"""
from __future__ import annotations

import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_serializer, model_validator

from src.schemas.framework_approval import approval_value_hash
from src.schemas.runtime_binding import RuntimeBinding
from src.schemas.framework_tool_projection import TOOL_PROJECTION_VERSION_KEY
from src.schemas.framework_cognitive_result import STRUCTURED_OUTPUT_VERSION_KEY, require_structured_output_version
from src.schemas.framework_summary import SUMMARY_COVERAGE_VERSION_KEY, require_summary_coverage_version
from src.schemas.framework_transcript import SUMMARY_CONTEXT_RUNTIME_VERSION
from src.schemas.framework_harness_settings import FrameworkHarnessSettings, HARNESS_SETTINGS_KEY


RESULT_PROJECTION_VERSION_KEY = "framework_result_projection_version"
TERMINAL_EVENT_PREPARATION_KEY = "framework_terminal_event_preparation"
FRAMEWORK_PAUSE_VERSION = 1
FRAMEWORK_PAUSE_VERSION_KEY = "framework_pause_version"
FRAMEWORK_PAUSE_MESSAGE_STAGE_VERSION = 32
FRAMEWORK_SUBAGENT_PAUSE_KEY = "framework_subagent_pause_version"
FRAMEWORK_SUBAGENT_PAUSE_VERSION = 1
FRAMEWORK_SUBAGENT_PAUSE_STAGE_VERSION = 61
FRAMEWORK_APPROVAL_PAUSE_VERSION = 1
FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY = "framework_approval_pause_version"
FRAMEWORK_APPROVAL_CHECKPOINT_PAUSE_KEY = "framework_approval_checkpoint_pause_version"


class FrameworkSubagentPausePosition(BaseModel):
    """Dynamic child head, tied to the parent task and its interrupt."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    checkpoint_namespace: str = Field(min_length=1)
    checkpoint_id: str = Field(min_length=1)
    subagent_type: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    task_name: str = Field(min_length=1)
    task_path: list[str] = Field(min_length=1)
    originals_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class FrameworkNativePause(BaseModel):
    """A root interrupt (v1), approval hold (v2) or dynamic child interrupt (v3)."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[1, 2, 3]
    protocol: Literal["enterprise_ai_qa_agent.framework_pause.v1"]
    turn_id: str = Field(min_length=1)
    boundary: Literal["before_model", "after_model", "waiting_approval"]
    reason: str
    interrupt_id: str = Field(min_length=1)
    checkpoint_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)
    task_name: str = Field(min_length=1)
    task_path: list[str | int | bool]
    resume_value: dict[str, str]
    subagent: FrameworkSubagentPausePosition | None = Field(default=None, exclude_if=lambda value: value is None)

    @model_validator(mode="before")
    @classmethod
    def require_position_format(cls, value):
        if isinstance(value, dict) and (type(value.get("schema_version")) is not int
            or ("subagent" in value) != (value.get("schema_version") == 3)):
            raise ValueError("Framework pause position differs from its selected version")
        return value

    @model_validator(mode="after")
    def verify_resume_identity(self):
        if self.schema_version == 2:
            import re

            valid_resume = (self.boundary == "waiting_approval"
                and set(self.resume_value) == {"type", "turn_id", "interrupts_sha256"}
                and self.resume_value["type"] == "framework_approval_checkpoint_resume"
                and self.resume_value["turn_id"] == self.turn_id
                and re.fullmatch(r"[0-9a-f]{64}", self.resume_value["interrupts_sha256"]) is not None)
        else:
            valid_resume = (self.boundary in {"before_model", "after_model"}
                and self.resume_value == {"type": "framework_pause_resume", "turn_id": self.turn_id})
        valid_path = bool(self.task_path) and all(not isinstance(part, str) or bool(part) for part in self.task_path)
        if self.schema_version == 1:
            valid_path = valid_path and all(type(part) is str for part in self.task_path)
        if self.schema_version == 3:
            valid_path = (valid_path and self.task_name == "tools" and self.subagent is not None
                and self.subagent.checkpoint_namespace == f"tools:{self.task_id}"
                and self.subagent.task_name == f"framework_pause.{self.boundary}"
                and all(self.subagent.task_path))
        if not valid_path or not valid_resume:
            raise ValueError("Framework native pause resume identity is invalid")
        return self

    def matches_subagent_topology(self, prepared, stage_version):
        return self.schema_version != 3 or (stage_version >= FRAMEWORK_SUBAGENT_PAUSE_STAGE_VERSION
            and prepared.feature_flags.get(FRAMEWORK_SUBAGENT_PAUSE_KEY) == FRAMEWORK_SUBAGENT_PAUSE_VERSION)


class FrameworkTerminalEventPreparation(BaseModel):
    """Frozen intent rules; checkpoint time is not an application commit time."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1]
    timestamp_source: Literal["native_checkpoint.ts"]
    pilot_stage: Literal["DA-E1", "DA-E2", "DA-E3", "DA-E4"]
    adapter_stage: Literal["DA-E1", "DA-E2", "DA-E3", "DA-E4"]

    @model_validator(mode="before")
    @classmethod
    def require_version(cls, value):
        if isinstance(value, dict) and type(value.get("schema_version")) is not int:
            raise ValueError("Terminal event preparation requires its explicit integer version")
        return value


class FrameworkProjectionIdentity(BaseModel):
    """Reserved before invocation, not a claim about graph completion time."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    binding: RuntimeBinding
    assistant_message_id: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    snapshot_version: int = Field(ge=1)
    snapshot_created_at: datetime


class FrameworkPauseResumeIntent(BaseModel):
    """Immutable input proof for continuing one persisted native pause."""
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    schema_version: Literal[1]
    origin_task_id: str = Field(min_length=1)
    predecessor_task_id: str = Field(min_length=1)
    snapshot_id: str = Field(min_length=1)
    snapshot_version: int = Field(ge=1)
    native_pause: FrameworkNativePause
    projection_identity: FrameworkProjectionIdentity

    @model_validator(mode="after")
    def verify_continuation_identity(self):
        binding = self.projection_identity.binding
        if (self.native_pause.turn_id != binding.turn_id
            or self.projection_identity.snapshot_id == self.snapshot_id
            or self.projection_identity.snapshot_version != self.snapshot_version + 1):
            raise ValueError("Framework pause continuation identity is invalid")
        return self


class FrameworkRuntimePreparation(BaseModel):
    """Application inputs absent from native checkpoints; grants no recovery."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    identity: FrameworkProjectionIdentity
    initial_state: dict[str, Any]


class _FrameworkGraphInputFields(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int
    runtime_kind: Literal["deepagents"] = "deepagents"
    session_id: str = Field(min_length=1)
    turn_id: str = Field(min_length=1)
    trace_id: str = Field(min_length=1)
    model_key: str = Field(min_length=1)
    checkpoint_namespace: str | None = None
    system_prompt: str
    messages: list[dict[str, Any]]
    framework_messages: list[dict[str, Any]]
    context: dict[str, Any]
    business_tool_keys: list[str]
    interrupt_tool_keys: list[str]
    feature_flags: dict[str, Any]
    asset_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @model_validator(mode="after")
    def verify_digest(self):
        payload = self.model_dump(mode="json", exclude={"asset_sha256"})
        if self.asset_sha256 != approval_value_hash(payload):
            raise ValueError("Graph input asset digest does not match its frozen contents")
        version = self.feature_flags.get("tool_projection_version")
        if "tool_projection_version" in self.feature_flags and (
            type(version) is not int or version not in {1, 2, 3} or self.schema_version != 2):
            raise ValueError("Tool projection material requires its supported prepared graph format")
        if "verification_projection_version" in self.feature_flags and (
            type(self.feature_flags["verification_projection_version"]) is not int
            or self.feature_flags["verification_projection_version"] not in {1, 2} or self.schema_version != 2):
            raise ValueError("Verification preparation requires its supported prepared graph format")
        if "result_projection_version" in self.feature_flags and (
            type(self.feature_flags["result_projection_version"]) is not int
            or self.feature_flags["result_projection_version"] != 1 or self.schema_version != 2):
            raise ValueError("Result projection requires its supported prepared graph format")
        if "terminal_event_projection_version" in self.feature_flags and (
            type(self.feature_flags["terminal_event_projection_version"]) is not int
            or self.feature_flags["terminal_event_projection_version"] != 1 or self.schema_version != 2):
            raise ValueError("Terminal event projection requires its supported prepared graph format")
        if "structured_output_version" in self.feature_flags:
            if require_structured_output_version(self.feature_flags["structured_output_version"]) is None:
                raise ValueError("Structured output requires its explicit selected version")
            if self.schema_version != 2:
                raise ValueError("Structured output requires its supported prepared graph format")
        if "summary_coverage_version" in self.feature_flags:
            if require_summary_coverage_version(self.feature_flags["summary_coverage_version"]) is None or self.schema_version != 2:
                raise ValueError("Native summary coverage requires its supported prepared graph format")
        if "harness_settings_version" in self.feature_flags:
            if (self.schema_version != 2 or type(self.feature_flags["harness_settings_version"]) is not int
                or self.feature_flags["harness_settings_version"] != 1):
                raise ValueError("Harness settings require their explicit prepared format")
            settings = self.harness_settings
            if any(self.feature_flags.get(flag) is not getattr(settings, name) for flag, name in (
                ("read_only_filesystem", "read_only_filesystem_enabled"),
                ("cognitive_planning", "cognitive_planning_enabled"),
                ("cognitive_subagents", "cognitive_subagents_enabled"))):
                raise ValueError("Harness settings differ from the frozen graph topology")
        if FRAMEWORK_PAUSE_VERSION_KEY in self.feature_flags and (
            self.schema_version != 2
            or type(self.feature_flags[FRAMEWORK_PAUSE_VERSION_KEY]) is not int
            or self.feature_flags[FRAMEWORK_PAUSE_VERSION_KEY] != FRAMEWORK_PAUSE_VERSION
        ):
            raise ValueError("Framework pause requires its supported prepared graph topology")
        if FRAMEWORK_SUBAGENT_PAUSE_KEY in self.feature_flags:
            version = self.feature_flags[FRAMEWORK_SUBAGENT_PAUSE_KEY]
            if (self.schema_version != 2 or type(version) is not int or version != FRAMEWORK_SUBAGENT_PAUSE_VERSION
                or self.feature_flags.get(FRAMEWORK_PAUSE_VERSION_KEY) != FRAMEWORK_PAUSE_VERSION
                or self.harness_settings is None or not self.harness_settings.cognitive_subagents_enabled
                or not self.harness_settings.read_only_filesystem_enabled):
                raise ValueError("Subagent pause requires the prepared read-only cognitive pause topology")
        if FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY in self.feature_flags and (
            self.schema_version != 2
            or type(self.feature_flags[FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY]) is not int
            or self.feature_flags[FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY] != FRAMEWORK_APPROVAL_PAUSE_VERSION
            or self.feature_flags.get(FRAMEWORK_PAUSE_VERSION_KEY) != FRAMEWORK_PAUSE_VERSION
        ):
            raise ValueError("Approval pause requires its versioned native pause preparation")
        if FRAMEWORK_APPROVAL_CHECKPOINT_PAUSE_KEY in self.feature_flags and (
            type(self.feature_flags[FRAMEWORK_APPROVAL_CHECKPOINT_PAUSE_KEY]) is not int
            or self.feature_flags[FRAMEWORK_APPROVAL_CHECKPOINT_PAUSE_KEY] != 1
            or self.feature_flags.get(FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY) != FRAMEWORK_APPROVAL_PAUSE_VERSION
        ):
            raise ValueError("Approval checkpoint pause requires its versioned approval preparation")
        return self

    @property
    def harness_settings(self):
        if "harness_settings_version" not in self.feature_flags:
            return None
        return FrameworkHarnessSettings.model_validate(self.context.get(HARNESS_SETTINGS_KEY))

    @property
    def native_pause_topology(self):
        return (self.feature_flags.get(FRAMEWORK_PAUSE_VERSION_KEY),
            self.feature_flags.get(FRAMEWORK_SUBAGENT_PAUSE_KEY))

    @property
    def required_message_stage_version(self):
        version = self.feature_flags.get("tool_projection_version")
        if FRAMEWORK_SUBAGENT_PAUSE_KEY in self.feature_flags:
            return FRAMEWORK_SUBAGENT_PAUSE_STAGE_VERSION
        if FRAMEWORK_APPROVAL_CHECKPOINT_PAUSE_KEY in self.feature_flags:
            return 39
        if FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY in self.feature_flags:
            return 37
        if FRAMEWORK_PAUSE_VERSION_KEY in self.feature_flags:
            return FRAMEWORK_PAUSE_MESSAGE_STAGE_VERSION
        if self.feature_flags.get("verification_projection_version") == 2:
            return 31
        if "harness_settings_version" in self.feature_flags:
            return 29
        if "summary_coverage_version" in self.feature_flags:
            return 28
        if "structured_output_version" in self.feature_flags:
            return 24
        if "terminal_event_projection_version" in self.feature_flags:
            return 21
        if "result_projection_version" in self.feature_flags:
            return 20
        if "verification_projection_version" in self.feature_flags:
            return 19
        return {1: 13, 2: 14, 3: 15}.get(version, 12 if self.schema_version == 2 else 1)


class FrameworkGraphInputAsset(_FrameworkGraphInputFields):
    schema_version: Literal[1] = 1


class FrameworkPreparedGraphInputAsset(_FrameworkGraphInputFields):
    schema_version: Literal[2] = 2
    runtime_preparation: FrameworkRuntimePreparation

    @model_validator(mode="after")
    def verify_preparation(self):
        binding = self.runtime_preparation.identity.binding
        state = self.runtime_preparation.initial_state
        if (binding.session_id != self.session_id or binding.turn_id != self.turn_id
            or binding.checkpoint_namespace != self.checkpoint_namespace
            or state.get("session_id") != self.session_id or state.get("turn_id") != self.turn_id
            or state.get("trace_id") != self.trace_id or state.get("selected_model_key") != self.model_key
            or (state.get("context_bundle") or {}).get("runtime_binding") != binding.model_dump(mode="json")):
            raise ValueError("Runtime preparation differs from its frozen graph binding or initial state")
        version = (state.get("context_bundle") or {}).get(TOOL_PROJECTION_VERSION_KEY)
        if version != self.feature_flags.get("tool_projection_version") or (version is not None and type(version) is not int):
            raise ValueError("Tool projection material format differs from its frozen runtime preparation")
        from src.schemas.framework_verification_projection import parse_verification_preparation, VERIFICATION_PREPARATION_KEY

        context = state.get("context_bundle") or {}
        if self.harness_settings is not None and context.get(HARNESS_SETTINGS_KEY) != self.harness_settings.model_dump():
            raise ValueError("Harness settings differ from their original runtime preparation")
        summary_version = context.get(SUMMARY_COVERAGE_VERSION_KEY)
        if binding.runtime_version == SUMMARY_CONTEXT_RUNTIME_VERSION:
            if (require_summary_coverage_version(summary_version) != 1
                or self.feature_flags.get("summary_coverage_version") != 1
                or self.context.get(SUMMARY_COVERAGE_VERSION_KEY) != 1):
                raise ValueError("Native summary coverage differs from its original graph format")
        elif SUMMARY_COVERAGE_VERSION_KEY in context or "summary_coverage_version" in self.feature_flags:
            raise ValueError("Native summary coverage cannot upgrade a historical runtime binding")
        pause_version = context.get(FRAMEWORK_PAUSE_VERSION_KEY)
        if (pause_version != self.feature_flags.get(FRAMEWORK_PAUSE_VERSION_KEY)
            or (pause_version is not None and type(pause_version) is not int)):
            raise ValueError("Framework pause topology differs from its original runtime preparation")
        if FRAMEWORK_SUBAGENT_PAUSE_KEY in self.feature_flags:
            for material in (self.context, context):
                version = material.get(FRAMEWORK_SUBAGENT_PAUSE_KEY)
                if type(version) is not int or version != self.feature_flags[FRAMEWORK_SUBAGENT_PAUSE_KEY]:
                    raise ValueError("Subagent pause topology differs from its original runtime preparation")
        approval_pause_version = context.get(FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY)
        if (approval_pause_version != self.feature_flags.get(FRAMEWORK_APPROVAL_PAUSE_VERSION_KEY)
            or (approval_pause_version is not None and type(approval_pause_version) is not int)):
            raise ValueError("Approval pause eligibility differs from its original runtime preparation")
        checkpoint_pause_version = context.get(FRAMEWORK_APPROVAL_CHECKPOINT_PAUSE_KEY)
        if (checkpoint_pause_version != self.feature_flags.get(FRAMEWORK_APPROVAL_CHECKPOINT_PAUSE_KEY)
            or (checkpoint_pause_version is not None and type(checkpoint_pause_version) is not int)):
            raise ValueError("Approval checkpoint pause differs from its original runtime preparation")
        if STRUCTURED_OUTPUT_VERSION_KEY in context or "structured_output_version" in self.feature_flags:
            version = require_structured_output_version(context.get(STRUCTURED_OUTPUT_VERSION_KEY))
            if version is None or version != self.feature_flags.get("structured_output_version"):
                raise ValueError("Structured output differs from its original graph format")
        result_version = context.get(RESULT_PROJECTION_VERSION_KEY)
        if RESULT_PROJECTION_VERSION_KEY in context or "result_projection_version" in self.feature_flags:
            if (type(result_version) is not int or result_version != 1
                or self.feature_flags.get("result_projection_version") != result_version):
                raise ValueError("Result projection differs from its original graph format")
        if VERIFICATION_PREPARATION_KEY in context or "verification_projection_version" in self.feature_flags:
            if VERIFICATION_PREPARATION_KEY not in context:
                raise ValueError("Verification preparation differs from its original graph format")
            preparation = parse_verification_preparation(context[VERIFICATION_PREPARATION_KEY]).require_context(context,
                session_id=self.session_id, turn_id=self.turn_id, trace_id=self.trace_id)
            if self.feature_flags.get("verification_projection_version") != preparation.schema_version:
                raise ValueError("Verification preparation differs from its original graph format")
        if TERMINAL_EVENT_PREPARATION_KEY in context or "terminal_event_projection_version" in self.feature_flags:
            if (self.feature_flags.get("terminal_event_projection_version") != 1
                or TERMINAL_EVENT_PREPARATION_KEY not in context or result_version != 1):
                raise ValueError("Terminal event preparation differs from its original graph format")
            FrameworkTerminalEventPreparation.model_validate(context[TERMINAL_EVENT_PREPARATION_KEY])
        return self


class FrameworkPauseResumeGraphInput(BaseModel):
    """Original native-pause invocation; no continuation or finalizer authority."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    owner_epoch: int = Field(ge=1, strict=True)
    invocation_source_task_id: str | None = Field(default=None, min_length=1)
    graph_input_asset: FrameworkPreparedGraphInputAsset

    @model_serializer(mode="wrap")
    def preserve_legacy_source(self, handler):
        value = handler(self)
        if self.invocation_source_task_id is None:
            value.pop("invocation_source_task_id", None)
        return value


class FrameworkApprovalGraphInput(BaseModel):
    """Original per-invocation preparation, not a decision or recovery proof."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    task_id: str = Field(min_length=1)
    attempt_id: str = Field(min_length=1)
    owner_epoch: int = Field(ge=1, strict=True)
    approval_id: str = Field(min_length=1)
    decision_id: str = Field(min_length=1)
    continue_from_checkpoint: bool = Field(strict=True)
    graph_input_asset: FrameworkPreparedGraphInputAsset

    @model_validator(mode="after")
    def verify_invocation_boundary(self):
        events = self.graph_input_asset.runtime_preparation.initial_state.get("event_log", [])
        if not isinstance(events, list) or not events or not isinstance(events[-1], dict):
            raise ValueError("Approval graph preparation has no original invocation boundary")
        event = events[-1]
        payload = event.get("payload", {})
        if (not isinstance(payload, dict) or event.get("type") != "turn.resumed" or payload.get("approval_id") != self.approval_id
            or payload.get("decision_id") != self.decision_id
            or payload.get("continue_from_checkpoint") is not self.continue_from_checkpoint):
            raise ValueError("Approval graph preparation differs from its original invocation boundary")
        return self


def parse_graph_input_asset(value) -> FrameworkGraphInputAsset | FrameworkPreparedGraphInputAsset:
    if isinstance(value, _FrameworkGraphInputFields):
        value = value.model_dump(mode="json")
    selected = FrameworkPreparedGraphInputAsset if value.get("schema_version") == 2 else FrameworkGraphInputAsset
    return selected.model_validate(value)


def graph_input_asset(
    *,
    session_id: str,
    turn_id: str,
    trace_id: str,
    model_key: str,
    checkpoint_namespace: str | None,
    system_prompt: str,
    messages: list[dict[str, Any]],
    framework_messages: list[dict[str, Any]],
    context: dict[str, Any],
    business_tool_keys: list[str],
    interrupt_tool_keys: list[str],
    feature_flags: dict[str, Any],
    runtime_preparation: FrameworkRuntimePreparation | None = None,
) -> FrameworkGraphInputAsset | FrameworkPreparedGraphInputAsset:
    payload = {
        "schema_version": 1,
        "runtime_kind": "deepagents",
        "session_id": session_id,
        "turn_id": turn_id,
        "trace_id": trace_id,
        "model_key": model_key,
        "checkpoint_namespace": checkpoint_namespace,
        "system_prompt": system_prompt,
        "messages": messages,
        "framework_messages": framework_messages,
        "context": context,
        "business_tool_keys": business_tool_keys,
        "interrupt_tool_keys": interrupt_tool_keys,
        "feature_flags": feature_flags,
    }
    if runtime_preparation is not None:
        payload.update(schema_version=2, runtime_preparation=runtime_preparation.model_dump(mode="json"))
    # Fail before persistence if an application value cannot be represented in
    # the durable JSON contract. Do not stringify arbitrary objects silently.
    payload = json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False))
    return parse_graph_input_asset({**payload, "asset_sha256": approval_value_hash(payload)})
