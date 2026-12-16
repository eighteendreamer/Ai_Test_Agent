"""Identity-bound native summary evidence, not permission to reuse an offload."""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from src.schemas.framework_approval import approval_value_hash


SUMMARY_COVERAGE_VERSION_KEY = "framework_summary_coverage_version"


def require_summary_coverage_version(version):
    if version is not None and (type(version) is not int or version != 1):
        raise ValueError("Native summary coverage requires its supported explicit version")
    return version


class FrameworkNativeSummaryCoverage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = 1
    scope: Literal["native_summary_coverage_only"] = "native_summary_coverage_only"
    covered_message_ids: list[str] = Field(min_length=1)
    covered_messages_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    summary_message: dict[str, Any]
    # A source marker only. Neither this path nor a content hash proves that
    # the corresponding offloaded file is readable by a later Turn.
    file_path: str | None = None

    @model_validator(mode="after")
    def validate_summary(self):
        from langchain_core.messages import HumanMessage, messages_from_dict

        identities = self.covered_message_ids
        if not all(identities) or len(set(identities)) != len(identities):
            raise ValueError("Native summary coverage requires unique stable message identities")
        message, = messages_from_dict([self.summary_message])
        if (not isinstance(message, HumanMessage) or not message.text.strip()
            or message.additional_kwargs.get("lc_source") != "summarization"):
            raise ValueError("Native summary coverage has no original nonempty summary message")
        return self

    def require_messages(self, messages):
        from src.application.deep_agents.framework_transcript import deserialize_messages
        from src.application.deep_agents.native_terminal import require_closed_native_messages
        from src.runtime.framework_message_stages import FrameworkMessageStageRecoveryRequired

        cutoff = len(self.covered_message_ids)
        prefix = messages[:cutoff]
        if (cutoff >= len(messages) or [item["data"].get("id") for item in prefix] != self.covered_message_ids
            or approval_value_hash(prefix) != self.covered_messages_sha256):
            raise ValueError("Native summary coverage differs from its original message prefix")
        try:
            require_closed_native_messages(deserialize_messages(messages))
            # Checking the actual retained tail catches a cutoff inside any
            # tool batch; the summary must never stand in for a tool result.
            require_closed_native_messages(deserialize_messages([self.summary_message, *messages[cutoff:]]))
        except FrameworkMessageStageRecoveryRequired as exc:
            raise ValueError("Native summary coverage splits or corrupts the tool protocol") from exc


def _summary_coverage(values):
    """Pure materialization from already verified native state; grants no rights.

    No upstream counterpart (checked: pinned SummarizationEvent, transcript
    identity mapping, v4 §5.1.5): upstream cutoff_index alone cannot identify
    an archived prefix. Keep its original message and content-bound identities.
    """
    from langchain_core.messages import BaseMessage, HumanMessage, messages_to_dict

    event = values.get("_summarization_event")
    if event is None:
        return None
    messages = values.get("messages")
    if (not isinstance(event, dict) or set(event) != {"cutoff_index", "summary_message", "file_path"}
        or not isinstance(messages, list) or type(event["cutoff_index"]) is not int
        or not isinstance(event["summary_message"], HumanMessage)
        or not all(isinstance(message, BaseMessage) for message in messages)
        or not 0 < event["cutoff_index"] < len(messages)):
        raise ValueError("Native summary event has no supported original coverage range")
    prefix = messages_to_dict(messages[:event["cutoff_index"]])
    return FrameworkNativeSummaryCoverage(covered_message_ids=[item["data"].get("id") for item in prefix],
        covered_messages_sha256=approval_value_hash(prefix),
        summary_message=messages_to_dict([event["summary_message"]])[0], file_path=event["file_path"])


def capture_native_summary_coverage(values):
    from langchain_core.messages import messages_to_dict

    material = _summary_coverage(values)
    if material is None:
        return None
    messages = values["messages"]
    material.require_messages(messages_to_dict(messages))
    return material.model_dump(mode="json", exclude_none=True)


def summary_source_proof(messages, values):
    """Bind an actual SDK summary input to its original checkpoint identities."""
    from langchain_core.messages import messages_to_dict

    rows = messages_to_dict(messages)
    ids = [row["data"].get("id") for row in rows]
    if not ids or ids[0] == "" or not all(ids[1:]) or len(set(ids)) != len(ids):
        raise ValueError("Summary source messages require stable identities")
    if ids[0]:
        return ids, approval_value_hash(rows), None
    # Deep Agents 0.7.13 _apply_event_to_messages prepends the prior
    # summary HumanMessage without an ID. Only the exact checkpoint event
    # can stand for its covered prefix. Never assign an ID to the SDK message.
    coverage = _summary_coverage(values)
    if coverage is None or rows[0] != coverage.summary_message:
        raise ValueError("Summary source differs from its original native summary event")
    ids = [*coverage.covered_message_ids, *ids[1:]]
    if len(set(ids)) != len(ids):
        raise ValueError("Summary source overlaps its original native prefix")
    return ids, _repeated_summary_hash(coverage, rows), 2


def _repeated_summary_hash(coverage, rows):
    return approval_value_hash({"coverage": coverage.model_dump(mode="json"), "input": rows})


def require_summary_source_proof(values, ids, digest, version):
    """Resolve a settled summary from native state without executing the model."""
    from langchain_core.messages import BaseMessage, messages_to_dict

    messages = values.get("messages")
    if (not ids or not isinstance(messages, list)
        or not all(isinstance(message, BaseMessage) for message in messages)):
        raise ValueError("Summary model response has no exact native source messages")
    wanted = set(ids)
    selected = [message for message in messages if message.id in wanted]
    if len(wanted) != len(ids) or [message.id for message in selected] != ids:
        raise ValueError("Summary model response has no exact native source messages")
    if version is None:
        expected = approval_value_hash(messages_to_dict(selected))
    elif type(version) is int and version == 2:
        coverage = _summary_coverage(values)
        if (coverage is None or coverage.summary_message["data"].get("id") is not None
            or ids[:len(coverage.covered_message_ids)] != coverage.covered_message_ids):
            raise ValueError("Summary model response differs from its original native summary event")
        tail = messages_to_dict(selected[len(coverage.covered_message_ids):])
        expected = _repeated_summary_hash(coverage, [coverage.summary_message, *tail])
    else:
        raise ValueError("Unsupported summary source version")
    if expected == digest:
        return
    raise ValueError("Summary model response source messages differ from native checkpoint")


def validate_summary_completion(context, summary, messages):
    version = require_summary_coverage_version(context.get(SUMMARY_COVERAGE_VERSION_KEY))
    if version is None:
        if "summary_coverage_version" in summary or "native_summary_coverage" in summary:
            raise ValueError("Native summary material cannot upgrade an unselected result contract")
        return None
    if (type(summary.get("summary_coverage_version")) is not int or summary["summary_coverage_version"] != version
        or "native_summary_coverage" not in summary):
        raise ValueError("Native summary completion has no original versioned coverage material")
    if summary["native_summary_coverage"] is None:
        return None
    material = FrameworkNativeSummaryCoverage.model_validate(summary["native_summary_coverage"])
    material.require_messages(messages)
    return material.model_dump(mode="json", exclude_none=True)
