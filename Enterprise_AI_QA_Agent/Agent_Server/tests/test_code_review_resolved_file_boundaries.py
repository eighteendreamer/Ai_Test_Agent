"""Captured hidden-path and in-root alias bypasses through official tools."""
from __future__ import annotations

import json
import logging
import os
import subprocess
from pathlib import Path

import pytest
from langchain_core.messages import AIMessage

from src.application.deep_agents import DeepAgentRuntimeAdapter, DeepAgentRuntimeRequest
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT
from tests.test_code_review_file_boundaries import PRIVATE, PUBLIC, ResearcherModel, ToolModel


LAYOUTS = ["hidden_child", "hidden_parent", "hidden_name", "directory_alias", "file_alias", "junction_alias"]


@pytest.fixture
def file_boundary_case(tmp_path, request):
    layout = request.param
    private_path = {
        "hidden_child": "secrets/.hidden/restricted-record.txt",
        "hidden_parent": ".hidden/secrets/restricted-record.txt",
        "hidden_name": ".secrets/restricted-record.txt",
    }.get(layout, "secrets/archive/restricted-record.txt")
    private = tmp_path / private_path
    private.parent.mkdir(parents=True)
    private.write_text(PRIVATE, encoding="utf-8")
    public = tmp_path / "public.txt"
    public.write_text(PUBLIC, encoding="utf-8")
    alias = None
    if layout in {"directory_alias", "file_alias", "junction_alias"}:
        alias = tmp_path / ("neutral-file.txt" if layout == "file_alias" else "neutral-directory")
        target = private if layout == "file_alias" else private.parent
        if layout == "junction_alias":
            if os.name != "nt":
                pytest.skip("Directory junctions are Windows-specific")
            created = subprocess.run(["cmd.exe", "/c", "mklink", "/J", str(alias), str(target)],
                capture_output=True, text=True, check=False)
            assert created.returncode == 0, (created.stdout, created.stderr)
        else:
            alias.symlink_to(target, target_is_directory=layout == "directory_alias")
        private_path = alias.name if layout == "file_alias" else f"{alias.name}/{private.name}"
    yield {
        "root": tmp_path, "layout": layout, "private": private, "public": public,
        "path": f"/{private_path}", "directory": "/" + str(Path(private_path).parent).replace("\\", "/"),
    }
    if alias is not None:
        if layout == "junction_alias":
            alias.rmdir()
        else:
            alias.unlink()
    assert private.read_text(encoding="utf-8") == PRIVATE
    assert public.read_text(encoding="utf-8") == PUBLIC


def arguments(case, tool):
    return {
        "read_file": {"file_path": case["path"]},
        "ls": {"path": case["directory"]},
        # A basename glob searches hidden ancestors too in the pinned SDK.
        "glob": {"pattern": "*.txt", "path": "/"},
        "grep": {"pattern": "SYNTHETIC", "path": "/", "output_mode": "content"},
    }[tool]


async def execute(case, model, *, researcher=False):
    async def resolve(_key):
        return model

    return await DeepAgentRuntimeAdapter(model_resolver=resolve).execute(DeepAgentRuntimeRequest(
        session_id="resolved-session", turn_id="resolved-turn", trace_id="resolved-trace",
        model_key="local-fake", system_prompt="Inspect one bounded project without changing files.",
        messages=[{"role": "user", "content": "Inspect the bounded local fixture."}],
        context={"project_root": str(case["root"])}, read_only_filesystem_enabled=True,
        cognitive_subagents_enabled=researcher,
    ))


@pytest.mark.asyncio
@pytest.mark.parametrize("file_boundary_case", LAYOUTS, indirect=True)
@pytest.mark.parametrize("tool", ["read_file", "ls", "glob", "grep"])
async def test_hidden_or_aliased_denied_files_do_not_reach_the_root_model(file_boundary_case, tool):
    case = file_boundary_case
    model = ToolModel(responses=[AIMessage(content="", tool_calls=[
        {"id": "scope-probe", "name": tool, "args": arguments(case, tool)},
        {"id": "public-read", "name": "read_file", "args": {"file_path": "/public.txt"}},
    ]), AIMessage(content="ROOT_RESOLVED_BOUNDARY_OK")])
    result = await execute(case, model)
    tools = {message["data"]["tool_call_id"]: message["data"]
        for message in result.framework_messages if message["type"] == "tool"}
    assert set(tools) == {"scope-probe", "public-read"}
    assert PRIVATE not in json.dumps(result.framework_messages)
    probe = tools["scope-probe"]
    if tool == "read_file" or (tool == "ls" and case["layout"] != "file_alias"):
        assert probe["status"] == "error" and "permission denied" in probe["content"].lower()
    else:
        assert probe["status"] == "success" and "public.txt" in probe["content"]
        assert "restricted-record.txt" not in probe["content"]
        assert "neutral-file.txt" not in probe["content"]
    assert tools["public-read"]["status"] == "success" and PUBLIC in tools["public-read"]["content"]
    assert result.output_text == "ROOT_RESOLVED_BOUNDARY_OK"


@pytest.mark.asyncio
@pytest.mark.parametrize("file_boundary_case", [item for item in LAYOUTS if item != "file_alias"], indirect=True)
@pytest.mark.parametrize("tool", ["read_file", "ls", "glob", "grep"])
async def test_researcher_cannot_bypass_the_resolved_directory_boundary(file_boundary_case, tool):
    model = ResearcherModel(probe_tool=tool, probe_args=arguments(file_boundary_case, tool))
    result = await execute(file_boundary_case, model, researcher=True)
    assert result.output_text == "ROOT_FILE_BOUNDARY_OK"
    assert [item["type"] for item in result.subagent_events] == ["started", "completed"]
    assert PRIVATE not in json.dumps(result.framework_messages)


def backend_for(root):
    kwargs, cleanup = DeepAgentRuntimeAdapter(model_resolver=lambda _: None)._configure_harness(
        object(), read_only_filesystem_enabled=True, read_only_max_file_size_mb=1,
        context={"project_root": str(root)},
    )
    assert cleanup is None
    return kwargs["backend"]


@pytest.mark.asyncio
@pytest.mark.parametrize("async_io", [False, True])
async def test_denied_content_is_never_opened_and_logs_do_not_include_paths(
    tmp_path, monkeypatch, caplog, async_io,
):
    private = tmp_path / "secrets" / ".hidden" / "restricted-record.txt"
    private.parent.mkdir(parents=True)
    private.write_text(PRIVATE, encoding="utf-8")
    (tmp_path / "public.txt").write_text(PUBLIC, encoding="utf-8")
    alias = tmp_path / "neutral-file.txt"
    alias.symlink_to(private)
    backend = backend_for(tmp_path)
    original_open = Path.open
    private_target = private.resolve()

    def guarded_open(path, *args, **kwargs):
        assert path.resolve() != private_target, "A denied file was opened before the path policy"
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", guarded_open)
    with caplog.at_level(logging.INFO, logger="src.application.deep_agents.read_only_backend"):
        for path in ("/secrets/.hidden/restricted-record.txt", "/neutral-file.txt"):
            read = await backend.aread(path) if async_io else backend.read(path)
            assert read.error and "permission denied" in read.error
        grep = await backend.agrep("SYNTHETIC", "/") if async_io else backend.grep("SYNTHETIC", "/")
        glob = await backend.aglob("*.txt", "/") if async_io else backend.glob("*.txt", "/")
        listing = await backend.als("/") if async_io else backend.ls("/")
    assert grep.error is None and [item["text"] for item in grep.matches] == [PUBLIC]
    assert glob.error is None and [item["path"] for item in glob.matches] == ["/public.txt"]
    assert listing.error is None and [item["path"] for item in listing.entries] == ["/public.txt"]
    records = [record for record in caplog.records if record.message == "framework_filesystem_read_denied"]
    assert {record.filesystem_boundary for record in records} == {"requested", "resolved"}
    for record in records:
        ContextFilter().filter(record)
        rendered = ContextFormatter(LOG_FORMAT).format(record)
        assert str(tmp_path) not in rendered and PRIVATE not in rendered
        assert "secrets" not in rendered and "restricted-record" not in rendered
        assert json.loads(rendered.split(" diagnostics=", 1)[1]) == {"filesystem_boundary": record.filesystem_boundary}


@pytest.mark.asyncio
@pytest.mark.parametrize("async_io", [False, True])
async def test_public_hidden_files_and_safe_aliases_remain_readable(tmp_path, async_io):
    public = tmp_path / ".github" / "workflows" / "ci.txt"
    public.parent.mkdir(parents=True)
    public.write_text(PUBLIC, encoding="utf-8")
    alias = tmp_path / "workflow-alias"
    alias.symlink_to(public.parent, target_is_directory=True)
    denied_alias = tmp_path / ".hidden" / "secrets-link"
    denied_alias.parent.mkdir()
    denied_alias.symlink_to(public.parent, target_is_directory=True)
    backend = backend_for(tmp_path)
    for path in ("/.github/workflows/ci.txt", "/workflow-alias/ci.txt"):
        read = await backend.aread(path) if async_io else backend.read(path)
        assert read.error is None and read.file_data["content"] == PUBLIC
    blocked = "/.hidden/secrets-link/ci.txt"
    read = await backend.aread(blocked) if async_io else backend.read(blocked)
    assert read.error and "permission denied" in read.error
    blocked_directory = "/.hidden/secrets-link"
    listing = await backend.als(blocked_directory) if async_io else backend.ls(blocked_directory)
    glob = await backend.aglob("*.txt", blocked_directory) if async_io else backend.glob("*.txt", blocked_directory)
    grep = await backend.agrep("SYNTHETIC", blocked_directory) if async_io else backend.grep("SYNTHETIC", blocked_directory)
    assert all(result.error and "permission denied" in result.error for result in (listing, glob, grep))
    allowed = await backend.agrep("SYNTHETIC", "/") if async_io else backend.grep("SYNTHETIC", "/")
    assert allowed.error is None and [item["text"] for item in allowed.matches] == [PUBLIC]
    assert public.read_text(encoding="utf-8") == PUBLIC
