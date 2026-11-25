from __future__ import annotations

import logging

import pytest

from src.application.runtime.tool_runtime_service import ToolExecutionContext, ToolRuntimeService
from src.core.log_format import ContextFilter, ContextFormatter, LOG_FORMAT


async def scan_tree(root):
    return await ToolRuntimeService()._run_project_tree_scanner(
        {"root_path": str(root), "max_depth": 4, "max_files": 50},
        ToolExecutionContext(
            session_id="tree-boundary-session",
            turn_id="tree-boundary-turn",
            trace_id="tree-boundary-trace",
            user_message="Inspect the selected project.",
            normalized_input="inspect project",
            context_bundle={},
        ),
    )


@pytest.mark.asyncio
async def test_project_tree_scan_does_not_include_external_file_symlink_metadata(tmp_path, caplog):
    root = tmp_path / "review-project"
    root.mkdir()
    inside_content = b"print('inside')\n"
    (root / "inside.py").write_bytes(inside_content)

    external = tmp_path / "outside-secret.py"
    external.write_text("outside metadata must remain outside the selected project\n" * 200, encoding="utf-8")
    (root / "linked.py").symlink_to(external)

    with caplog.at_level(logging.INFO, logger="src.application.runtime.tool_runtime_service"):
        result = await scan_tree(root)

    summary = result["tree_summary"]
    assert summary["scanned_file_count"] == 1
    assert result["sample_files"] == [
        {"path": "inside.py", "extension": ".py", "size_bytes": len(inside_content)}
    ]
    assert summary["extensions"] == {".py": 1}
    assert {entry["name"] for entry in summary["top_entries"]} == {"inside.py"}
    records = [record for record in caplog.records if record.message == "code_review_project_tree_symlink_skipped"]
    assert records and all(record.reason == "outside_project_root" for record in records)
    for record in records:
        ContextFilter().filter(record)
        rendered = ContextFormatter(LOG_FORMAT).format(record)
        assert str(tmp_path) not in rendered and external.name not in rendered


@pytest.mark.asyncio
async def test_project_tree_scan_keeps_in_root_file_symlink_metadata(tmp_path):
    root = tmp_path / "review-project"
    root.mkdir()
    content = b"print('inside')\n"
    (root / "inside.py").write_bytes(content)
    (root / "inside-alias.py").symlink_to(root / "inside.py")

    result = await scan_tree(root)

    assert {item["path"] for item in result["sample_files"]} == {"inside.py", "inside-alias.py"}
    assert {item["size_bytes"] for item in result["sample_files"]} == {len(content)}
