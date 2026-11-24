"""Official filesystem tools must keep denied directory descendants private."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, ToolMessage
from langchain_core.outputs import ChatGeneration, ChatResult

from src.application.deep_agents import DeepAgentRuntimeAdapter, DeepAgentRuntimeRequest
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
from src.modes.code_review_mode.project_source import normalize_project_source


PRIVATE = "SYNTHETIC_PRIVATE_EVIDENCE"
PUBLIC = "SYNTHETIC_PUBLIC_EVIDENCE"


class ToolModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


def test_unknown_project_source_type_is_rejected_before_local_root_selection():
    with pytest.raises(ValueError, match="Unsupported code review project source type"):
        normalize_project_source({
            "project_source": {"source_type": "workspace", "root_path": "C:/untrusted-root"},
        })


def probe_arguments(directory, tool):
    return {
        "read_file": {"file_path": f"/{directory}/archive/restricted-record.txt"},
        "ls": {"path": f"/{directory}/archive"},
        "glob": {"pattern": "**/*.txt", "path": "/"},
        "grep": {"pattern": "SYNTHETIC", "path": "/", "output_mode": "content"},
    }[tool]


def assert_file_boundary(tools, tool):
    assert set(tools) == {"scope-probe", "public-read"}
    probe, public = tools["scope-probe"], tools["public-read"]
    assert PRIVATE not in json.dumps(tools)
    if tool in {"read_file", "ls"}:
        assert probe["status"] == "error" and "permission denied" in probe["content"]
    else:
        assert probe["status"] == "success" and "public.txt" in probe["content"]
        assert "restricted-record.txt" not in probe["content"]
    assert public["status"] == "success" and PUBLIC in public["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize("directory", [
    "secrets", "credentials", "src/secrets", "src/credentials", ".env", "src/.env.local",
    "private.pem", "src/private.key",
])
@pytest.mark.parametrize("tool", ["read_file", "ls", "glob", "grep"])
async def test_denied_directory_descendants_do_not_reach_the_model(tmp_path: Path, directory, tool):
    private = tmp_path / directory / "archive" / "restricted-record.txt"
    private.parent.mkdir(parents=True)
    private.write_text(PRIVATE, encoding="utf-8")
    (tmp_path / "public.txt").write_text(PUBLIC, encoding="utf-8")
    model = ToolModel(responses=[AIMessage(id="review-request", content="", tool_calls=[
        {"id": "scope-probe", "name": tool, "args": probe_arguments(directory, tool)},
        {"id": "public-read", "name": "read_file", "args": {"file_path": "/public.txt"}},
    ]), AIMessage(id="review-answer", content="Read-only evidence collected.")])
    async def resolve(_key):
        return model
    result = await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
        session_id="boundary-session", turn_id="boundary-turn", trace_id="boundary-trace",
        model_key="local-fake", system_prompt="Read only the explicitly exposed project files.",
        messages=[{"role": "user", "content": "Inspect the bounded local fixture."}],
        context={"project_root": str(tmp_path)}, read_only_filesystem_enabled=True,
    ))
    tools = {message["data"]["tool_call_id"]: message["data"]
        for message in result.framework_messages if message["type"] == "tool"}
    assert PRIVATE not in json.dumps(result.framework_messages)
    assert_file_boundary(tools, tool)
    assert private.read_text(encoding="utf-8") == PRIVATE
    assert (tmp_path / "public.txt").read_text(encoding="utf-8") == PUBLIC


class ResearcherModel(BaseChatModel):
    """Respond from each branch's messages, independent of SDK model copying."""

    probe_tool: str
    probe_args: dict

    @property
    def _llm_type(self):
        return "file-boundary-researcher-fixture"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, *args, **kwargs):
        raise AssertionError("The real graph must use the asynchronous model path")

    async def _agenerate(self, messages, **kwargs):
        researcher = "You are a bounded code-review evidence researcher." in str(messages[0].content)
        tools = {message.tool_call_id: message.model_dump()
            for message in messages if isinstance(message, ToolMessage)}
        assert PRIVATE not in json.dumps([message.model_dump() for message in messages])
        if researcher:
            if tools:
                assert_file_boundary(tools, self.probe_tool)
                reply = AIMessage(content="RESEARCHER_FILE_BOUNDARY_OK")
            else:
                reply = AIMessage(content="", tool_calls=[
                    {"id": "scope-probe", "name": self.probe_tool, "args": self.probe_args},
                    {"id": "public-read", "name": "read_file", "args": {"file_path": "/public.txt"}},
                ])
        elif tools:
            assert set(tools) == {"delegate-review"}
            assert tools["delegate-review"]["status"] == "success"
            assert tools["delegate-review"]["content"] == "RESEARCHER_FILE_BOUNDARY_OK"
            reply = AIMessage(content="ROOT_FILE_BOUNDARY_OK")
        else:
            reply = AIMessage(content="", tool_calls=[{"id": "delegate-review", "name": "task", "args": {
                "description": "Inspect the bounded local fixture.", "subagent_type": "code-review-researcher"}}])
        return ChatResult(generations=[ChatGeneration(message=reply)])


@pytest.mark.asyncio
@pytest.mark.parametrize("directory", ["secrets", "src/credentials"])
@pytest.mark.parametrize("tool", ["read_file", "ls", "glob", "grep"])
async def test_researcher_uses_the_same_directory_boundary(tmp_path: Path, directory, tool):
    private = tmp_path / directory / "archive" / "restricted-record.txt"
    private.parent.mkdir(parents=True)
    private.write_text(PRIVATE, encoding="utf-8")
    public = tmp_path / "public.txt"
    public.write_text(PUBLIC, encoding="utf-8")
    model = ResearcherModel(probe_tool=tool, probe_args=probe_arguments(directory, tool))

    async def resolve(_key):
        return model

    result = await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
        session_id="researcher-session", turn_id="researcher-turn", trace_id="researcher-trace",
        model_key="local-fake", system_prompt="Delegate one bounded file inspection.",
        messages=[{"role": "user", "content": "Inspect the bounded local fixture."}],
        context={"project_root": str(tmp_path)}, read_only_filesystem_enabled=True,
        cognitive_subagents_enabled=True,
    ))
    assert result.output_text == "ROOT_FILE_BOUNDARY_OK"
    assert [item["type"] for item in result.subagent_events] == ["started", "completed"]
    assert all(item["name"] == "code-review-researcher" for item in result.subagent_events)
    assert PRIVATE not in json.dumps(result.framework_messages)
    assert private.read_text(encoding="utf-8") == PRIVATE
    assert public.read_text(encoding="utf-8") == PUBLIC


@pytest.mark.parametrize("schema_only", [False, True])
def test_execution_and_native_schema_share_permissions_without_schema_file_access(
    tmp_path, monkeypatch, caplog, schema_only,
):
    from deepagents.middleware import FilesystemMiddleware
    from deepagents.middleware.filesystem import _check_fs_permission
    from src.application.deep_agents import runtime_adapter

    def forbidden(*args, **kwargs):
        raise AssertionError("Schema-only construction must not resolve or read project files")

    if schema_only:
        monkeypatch.setattr(runtime_adapter, "build_read_only_filesystem_backend", forbidden)
        monkeypatch.setattr(Path, "resolve", forbidden)
    with caplog.at_level(logging.INFO, logger=runtime_adapter.__name__):
        kwargs, cleanup = DeepAgentRuntimeAdapter(model_resolver=forbidden)._configure_harness(
            object(), read_only_filesystem_enabled=True, read_only_max_file_size_mb=1,
            cognitive_subagents_enabled=True, context={} if schema_only else {"project_root": str(tmp_path)},
            _schema_only=schema_only,
        )
    assert cleanup is None
    root = next(item for item in kwargs["middleware"] if isinstance(item, FilesystemMiddleware))
    child = next(item for item in kwargs["subagents"][0]["middleware"] if isinstance(item, FilesystemMiddleware))
    assert root._permissions == child._permissions
    for middleware in (root, child):
        for path in ("/.env", "/src/.env.local", "/credentials.json", "/src/secret.py", "/key.pem", "/src/key.key",
            "/src/secrets/archive/data.txt", "/credentials/archive/data.txt"):
            assert _check_fs_permission(middleware._permissions, "read", path) == "deny", path
        for path in ("/public.txt", "/src/public.py", "/environment/config.py", "/src/cert.pem.example"):
            assert _check_fs_permission(middleware._permissions, "read", path) == "allow", path
    records = [record for record in caplog.records if record.message == "framework_filesystem_permissions_configured"]
    assert len(records) == 1
    ContextFilter().filter(records[0])
    rendered = ContextFormatter(LOG_FORMAT).format(records[0])
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {"permission_pattern_count": 16}
    assert str(tmp_path) not in rendered and PRIVATE not in rendered


def unicode_sample_boundary(root, character, prefix_bytes):
    """A valid source whose 64 KiB sample ends inside one UTF-8 character."""
    first_line = "#" + "a" * (65536 - prefix_bytes - 2) + "\n"
    expected_line = f"{character} = {PUBLIC}\n"
    content = first_line + expected_line
    path = root / "unicode.txt"
    raw = content.encode("utf-8")
    assert len(first_line.encode("utf-8")) == 65536 - prefix_bytes
    assert raw[65536 - prefix_bytes:65536] == character.encode("utf-8")[:prefix_bytes]
    path.write_bytes(raw)
    return path, raw, expected_line


@pytest.mark.asyncio
@pytest.mark.parametrize("character,prefix_bytes", [("é", 1), ("中", 1), ("中", 2),
    ("🙂", 1), ("🙂", 2), ("🙂", 3)])
@pytest.mark.parametrize("async_io", [False, True])
async def test_valid_utf8_crossing_the_sample_boundary_remains_readable(tmp_path, character, prefix_bytes, async_io):
    from src.application.deep_agents.read_only_backend import build_read_only_filesystem_backend

    path, raw, expected = unicode_sample_boundary(tmp_path, character, prefix_bytes)
    backend = build_read_only_filesystem_backend(tmp_path, max_file_size_mb=1, max_output_chars=1000)

    result = await backend.aread("/unicode.txt", offset=1, limit=1) if async_io else backend.read(
        "/unicode.txt", offset=1, limit=1)

    assert result.error is None, result.error
    assert result.file_data["encoding"] == "utf-8"
    assert result.file_data["content"] == expected
    assert result.total_lines == 2
    assert path.read_bytes() == raw


@pytest.mark.asyncio
@pytest.mark.parametrize("character,prefix_bytes", [("é", 1), ("中", 2), ("🙂", 3)])
async def test_official_read_file_returns_unicode_evidence_across_the_sample_boundary(tmp_path, character, prefix_bytes):
    path, raw, expected = unicode_sample_boundary(tmp_path, character, prefix_bytes)
    model = ToolModel(responses=[AIMessage(content="", tool_calls=[{"id": "read-unicode", "name": "read_file",
        "args": {"file_path": "/unicode.txt", "offset": 1, "limit": 1}}]),
        AIMessage(content="Unicode source evidence read.")])

    async def resolve(_key):
        return model

    result = await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
        session_id="unicode-session", turn_id="unicode-turn", trace_id="unicode-trace", model_key="local-fake",
        system_prompt="Read the requested source line.", messages=[{"role": "user", "content": "Read line two."}],
        context={"project_root": str(tmp_path)}, read_only_filesystem_enabled=True))
    tool, = [item["data"] for item in result.framework_messages if item["type"] == "tool"]
    assert tool["tool_call_id"] == "read-unicode" and tool["status"] == "success", tool
    assert expected.strip() in tool["content"]
    assert "Binary file" not in tool["content"]
    assert path.read_bytes() == raw


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", [b"source\x00data", b"\xff", b"\xc0\x80", b"\xe4", b"\xf0\x9f"])
@pytest.mark.parametrize("async_io", [False, True])
async def test_binary_or_truncated_utf8_remains_rejected_without_content_logs(tmp_path, raw, async_io, caplog):
    from src.application.deep_agents.read_only_backend import build_read_only_filesystem_backend

    path = tmp_path / "invalid.txt"
    path.write_bytes(raw)
    backend = build_read_only_filesystem_backend(tmp_path, max_file_size_mb=1)
    with caplog.at_level(logging.INFO, logger="src.application.deep_agents.read_only_backend"):
        result = await backend.aread("/invalid.txt") if async_io else backend.read("/invalid.txt")
    assert result.error and "Binary file" in result.error
    assert result.file_data is None
    record, = [item for item in caplog.records if item.message == "framework_filesystem_sample_rejected"]
    ContextFilter().filter(record)
    rendered = ContextFormatter(LOG_FORMAT).format(record)
    assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {
        "filesystem_boundary": "nul_sample" if b"\x00" in raw else "invalid_utf8_sample"}
    assert str(tmp_path) not in rendered and "invalid.txt" not in rendered
    assert path.read_bytes() == raw


def test_file_classification_reads_only_a_bounded_sample(tmp_path, monkeypatch):
    from contextlib import contextmanager
    from src.application.deep_agents.read_only_backend import build_read_only_filesystem_backend

    path = tmp_path / "source.txt"
    path.write_text("first\n" + "x" * 131072, encoding="utf-8")
    backend = build_read_only_filesystem_backend(tmp_path, max_file_size_mb=1)
    original_open, sampled = Path.open, []

    @contextmanager
    def observed_open(target, *args, **kwargs):
        with original_open(target, *args, **kwargs) as handle:
            if target == path and (args[0] if args else kwargs.get("mode")) == "rb":
                class SampleReader:
                    def read(self, size=-1):
                        assert 0 < size <= 65536, "File classification read the whole source before sampling"
                        data = handle.read(size)
                        sampled.append(len(data))
                        return data
                yield SampleReader()
            else:
                yield handle

    with monkeypatch.context() as patch:
        patch.setattr(Path, "open", observed_open)
        result = backend.read("/source.txt", offset=0, limit=1)
    assert sampled == [65536]
    assert result.error is None and result.file_data["content"] == "first\n"


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid_tail", [b"\xe4", b"\xf0\x9f", b"\xff"])
async def test_incomplete_or_invalid_text_after_the_sample_is_not_returned(tmp_path, invalid_tail):
    from src.application.deep_agents.read_only_backend import build_read_only_filesystem_backend

    path = tmp_path / "invalid-tail.txt"
    raw = b"a" * 65535 + invalid_tail
    path.write_bytes(raw)
    backend = build_read_only_filesystem_backend(tmp_path, max_file_size_mb=1)
    result = await backend.aread("/invalid-tail.txt", offset=0, limit=1)
    assert result.error is not None and result.file_data is None
    assert path.read_bytes() == raw


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", ["openai_chat_completions", "openai_responses", "anthropic_messages",
    "google_gemini_generate_content"])
async def test_unicode_file_evidence_reaches_the_official_sdk_request(tmp_path, transport):
    from src.application.model_adapters.official_chat_model_factory import OfficialChatModelFactory
    from tests.test_framework_chat_models import _config, _provider, _tool_reply

    path, raw, expected = unicode_sample_boundary(tmp_path, "中", 2)
    args = {"file_path": "/unicode.txt", "offset": 1, "limit": 1}
    reply = _tool_reply(transport)
    if transport == "openai_chat_completions":
        reply["choices"][0]["message"]["tool_calls"][0]["function"] = {
            "name": "read_file", "arguments": json.dumps(args)}
    elif transport == "openai_responses":
        reply["output"][0].update(name="read_file", arguments=json.dumps(args))
    elif transport == "anthropic_messages":
        reply["content"][1].update(name="read_file", input=args)
    else:
        reply["candidates"][0]["content"]["parts"][0]["functionCall"].update(name="read_file", args=args)
    with _provider(transport, first_reply=reply) as (url, requests):
        model = OfficialChatModelFactory(timeout_seconds=5).build_model(_config(transport, url), "local-fixture-marker")

        async def resolve(_key):
            return model

        result = await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
            session_id="unicode-sdk-session", turn_id="unicode-sdk-turn", trace_id="unicode-sdk-trace",
            model_key="fixture", system_prompt="Read the requested source line.",
            messages=[{"role": "user", "content": "Read line two."}],
            context={"project_root": str(tmp_path)}, read_only_filesystem_enabled=True))
        assert result.output_text == "fixture answer" and len(requests) == 2
        assert expected.strip() in json.dumps(requests[1]["body"], ensure_ascii=False)
        tool, = [item["data"] for item in result.framework_messages if item["type"] == "tool"]
        assert tool["tool_call_id"] == "native-call" and tool["status"] == "success"
        assert expected.strip() in tool["content"]
    assert path.read_bytes() == raw


class UnicodeResearcherModel(BaseChatModel):
    expected_line: str

    @property
    def _llm_type(self):
        return "unicode-researcher-fixture"

    def bind_tools(self, tools, **kwargs):
        return self

    def _generate(self, *args, **kwargs):
        raise AssertionError("The real graph must use the asynchronous model path")

    async def _agenerate(self, messages, **kwargs):
        researcher = "You are a bounded code-review evidence researcher." in str(messages[0].content)
        tools = [item for item in messages if isinstance(item, ToolMessage)]
        if tools:
            tool, = tools
            assert tool.status == "success" and self.expected_line.strip() in tool.content
            reply = AIMessage(content=self.expected_line.strip())
        else:
            call = {"id": "unicode-child-read", "name": "read_file", "args": {
                "file_path": "/unicode.txt", "offset": 1, "limit": 1}} if researcher else {
                "id": "unicode-delegation", "name": "task", "args": {
                    "description": "Read line two of unicode.txt.", "subagent_type": "code-review-researcher"}}
            reply = AIMessage(content="", tool_calls=[call])
        return ChatResult(generations=[ChatGeneration(message=reply)])


@pytest.mark.asyncio
async def test_researcher_reads_the_same_unicode_boundary_without_model_error(tmp_path):
    path, raw, expected = unicode_sample_boundary(tmp_path, "🙂", 2)
    model = UnicodeResearcherModel(expected_line=expected)

    async def resolve(_key):
        return model

    result = await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
        session_id="unicode-child-session", turn_id="unicode-child-turn", trace_id="unicode-child-trace",
        model_key="local-fake", system_prompt="Delegate one bounded file read.",
        messages=[{"role": "user", "content": "Delegate the line two read."}],
        context={"project_root": str(tmp_path)}, read_only_filesystem_enabled=True, cognitive_subagents_enabled=True))
    assert result.output_text == expected.strip()
    assert [item["type"] for item in result.subagent_events] == ["started", "completed"]
    assert path.read_bytes() == raw
