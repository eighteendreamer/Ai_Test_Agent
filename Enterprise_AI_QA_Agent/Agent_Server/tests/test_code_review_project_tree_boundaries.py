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


@pytest.mark.asyncio
async def test_code_review_bootstrap_carries_only_scoped_tree_metadata(tmp_path, monkeypatch):
    root = tmp_path / "review-project"
    root.mkdir()
    inside_content = b"print('inside')\n"
    (root / "inside.py").write_bytes(inside_content)
    (root / "inside-alias.py").symlink_to(root / "inside.py")

    external = tmp_path / "outside-secret.py"
    external.write_text("outside target must not enter the code review bootstrap\n" * 100, encoding="utf-8")
    (root / "linked.py").symlink_to(external)
    external_directory = tmp_path / "outside-directory"
    external_directory.mkdir()
    external_directory_file = external_directory / "private.py"
    external_directory_file.write_text("directory target must remain outside the review scope\n", encoding="utf-8")
    (root / "linked-directory").symlink_to(external_directory, target_is_directory=True)

    service = ToolRuntimeService()

    async def no_diff(arguments, context):
        return {
            "ok": True,
            "diff_mode": "working_tree",
            "commit_range": "",
            "status_lines": [],
            "diff_stat": "",
            "diff_text": "",
            "truncated": False,
        }

    monkeypatch.setattr(service, "_run_project_diff_reader", no_diff)
    bootstrap = await service._build_code_review_bootstrap(
        {"root_path": str(root), "max_depth": 4, "max_files": 50},
        ToolExecutionContext(
            session_id="tree-bootstrap-session",
            turn_id="tree-bootstrap-turn",
            trace_id="tree-bootstrap-trace",
            user_message="Review the selected project.",
            normalized_input="review project",
            context_bundle={},
        ),
    )

    assert bootstrap["ok"] is True
    assert bootstrap["tree_summary"]["scanned_file_count"] == 2
    assert {
        item["path"]: item["size_bytes"] for item in bootstrap["sample_files"]
    } == {"inside.py": len(inside_content), "inside-alias.py": len(inside_content)}
    expected_top_entries = {"inside.py", "inside-alias.py"}
    assert {entry["name"] for entry in bootstrap["source_info"]["top_entries"]} == expected_top_entries
    assert {entry["name"] for entry in bootstrap["tree_summary"]["top_entries"]} == expected_top_entries
    assert external.name not in repr(bootstrap)
    assert external_directory.name not in repr(bootstrap)
    assert external.read_text(encoding="utf-8") not in repr(bootstrap)
    assert external_directory_file.read_text(encoding="utf-8") not in repr(bootstrap)
