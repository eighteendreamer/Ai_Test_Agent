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


PRIVATE = "SYNTHETIC_PRIVATE_EVIDENCE"
PUBLIC = "SYNTHETIC_PUBLIC_EVIDENCE"


class ToolModel(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs):
        return self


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
