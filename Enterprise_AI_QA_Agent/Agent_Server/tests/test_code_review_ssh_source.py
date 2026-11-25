from __future__ import annotations

import asyncio
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from src.application.runtime.tool_runtime_service import (
    ToolExecutionContext,
    ToolRuntimeService,
)
from src.modes.code_review_mode.models import ProjectSource


def _remote_path(path: Path) -> str:
    if os.name != "nt":
        return path.as_posix()
    if not shutil.which("wsl.exe"):
        pytest.skip("WSL is required for the local POSIX shell regression on Windows")
    result = subprocess.run(
        ["wsl.exe", "--", "wslpath", "-a", str(path).replace("\\", "/")],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        pytest.skip(f"No usable WSL POSIX shell: {result.stderr.strip()}")
    return result.stdout.strip()


class _LocalRemoteShell(ToolRuntimeService):
    async def _run_ssh_shell(self, project_source, remote_script, *, timeout_seconds):
        command = ["wsl.exe", "--", "sh"] if os.name == "nt" else ["sh"]
        completed = await asyncio.to_thread(
            subprocess.run,
            command,
            input=remote_script,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
        return {
            "ok": completed.returncode == 0,
            "stdout": completed.stdout,
            "stderr": completed.stderr,
            "exit_code": completed.returncode,
        }


def _create_ssh_tree_exclusion_project(tmp_path: Path) -> tuple[str, bool]:
    files = {
        "inside.txt": "inside\n",
        "src/ignored[1].py": "excluded literal\n",
        "src/IGNORED[1].py": "excluded case variant\n",
        "src/ignored1.py": "keep glob neighbor\n",
    }
    if os.name != "nt":
        root = tmp_path / "repo"
        for relative_path, content in files.items():
            path = root / relative_path
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        return root.as_posix(), False

    wsl = shutil.which("wsl.exe")
    if not wsl:
        pytest.skip("WSL is required for the case-sensitive SSH tree fixture")
    created = subprocess.run(
        [wsl, "--", "mktemp", "-d", "/tmp/code-review-find-XXXXXX"],
        capture_output=True,
        text=True,
        check=False,
    )
    if created.returncode:
        pytest.skip(f"No usable WSL temporary filesystem: {created.stderr.strip()}")
    remote_root = created.stdout.strip()
    if not remote_root.startswith("/tmp/code-review-find-"):
        pytest.fail(f"WSL returned an unexpected temporary path: {remote_root!r}")
    script = f"ROOT={shlex.quote(remote_root)}; mkdir -p \"$ROOT/src\"; " + "; ".join(
        f"printf '%s\\n' {shlex.quote(content.rstrip())} > \"$ROOT/{relative_path}\""
        for relative_path, content in files.items()
    )
    populated = subprocess.run(
        [wsl, "--", "sh"],
        input=script,
        capture_output=True,
        text=True,
        check=False,
    )
    if populated.returncode:
        subprocess.run([wsl, "--", "rm", "-r", "--", remote_root], capture_output=True, text=True, check=False)
        pytest.fail(populated.stderr or populated.stdout or "Failed to populate WSL tree fixture.")
    return remote_root, True


def _remove_ssh_tree_exclusion_project(remote_root: str, created_in_wsl: bool) -> None:
    if not created_in_wsl:
        return
    if not remote_root.startswith("/tmp/code-review-find-"):
        pytest.fail(f"Refusing to remove unexpected WSL fixture path: {remote_root!r}")
    completed = subprocess.run(
        ["wsl.exe", "--", "rm", "-r", "--", remote_root],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr or completed.stdout


@pytest.mark.asyncio
async def test_ssh_project_tree_scan_reports_truncated_only_when_more_files_exist(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    for index in range(20):
        (root / f"file-{index:02}.py").write_text("pass\n", encoding="utf-8")

    runtime = _LocalRemoteShell()
    remote_root = _remote_path(root)
    context = ToolExecutionContext(
        session_id="ssh-tree-truncation-session",
        turn_id="ssh-tree-truncation-turn",
        trace_id="ssh-tree-truncation-trace",
        user_message="Inspect the selected remote project.",
        normalized_input="inspect remote project",
        context_bundle={},
    )
    arguments = {
        "source_type": "ssh",
        "root_path": remote_root,
        "ssh": {"host": "localhost"},
        "max_depth": 3,
        "max_files": 20,
    }

    exact_limit = await runtime._run_project_tree_scanner(arguments, context)

    assert exact_limit["tree_summary"]["scanned_file_count"] == 20
    assert exact_limit["tree_summary"]["scan_truncated"] is False

    (root / "file-20.py").write_text("pass\n", encoding="utf-8")
    over_limit = await runtime._run_project_tree_scanner(arguments, context)

    assert over_limit["tree_summary"]["scanned_file_count"] == 20
    assert over_limit["tree_summary"]["scan_truncated"] is True


@pytest.mark.asyncio
async def test_ssh_project_tree_filters_excluded_top_entries_before_limit(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    for index in range(26):
        (root / f"excluded-{index:02}.py").write_text("pass\n", encoding="utf-8")

    remote_root = _remote_path(root)
    find_command = ["wsl.exe", "--", "find", remote_root, "-mindepth", "1", "-maxdepth", "1"]
    if os.name != "nt":
        find_command = ["find", remote_root, "-mindepth", "1", "-maxdepth", "1"]
    ordered_entries = subprocess.run(
        find_command,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ordered_entries.returncode == 0, ordered_entries.stderr or ordered_entries.stdout
    ordered_names = [line.rsplit("/", 1)[-1] for line in ordered_entries.stdout.splitlines()]
    assert len(ordered_names) == 26
    excluded_paths = ordered_names[:25]
    visible_name = ordered_names[25]

    runtime = _LocalRemoteShell()
    source_info = await runtime._collect_ssh_source_info(
        ProjectSource(source_type="ssh", root_path=remote_root, ssh={"host": "localhost"}),
        timeout_seconds=30,
        ignored_names=set(excluded_paths),
    )
    assert {entry["name"] for entry in source_info["top_entries"]} == {visible_name}

    result = await runtime._run_project_tree_scanner(
        {
            "source_type": "ssh",
            "root_path": remote_root,
            "ssh": {"host": "localhost"},
            "excluded_paths": excluded_paths,
            "max_depth": 3,
            "max_files": 20,
        },
        ToolExecutionContext(
            session_id="ssh-tree-top-limit-session",
            turn_id="ssh-tree-top-limit-turn",
            trace_id="ssh-tree-top-limit-trace",
            user_message="Inspect the selected remote project.",
            normalized_input="inspect remote project",
            context_bundle={},
        ),
    )

    assert {entry["name"] for entry in result["tree_summary"]["top_entries"]} == {visible_name}
    assert {item["path"] for item in result["sample_files"]} == {visible_name}


@pytest.mark.asyncio
async def test_ssh_project_file_reader_stays_within_declared_root(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "inside.txt").write_text("INSIDE_MARKER\n", encoding="utf-8")
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_MARKER\n", encoding="utf-8")
    remote_root = _remote_path(root)
    remote_outside = _remote_path(outside)
    runtime = _LocalRemoteShell()
    context = ToolExecutionContext(
        session_id="session",
        turn_id="turn",
        trace_id="trace",
        user_message="Read a project file",
        normalized_input="Read a project file",
        context_bundle={},
    )
    source = {"source_type": "ssh", "root_path": remote_root, "ssh": {"host": "localhost"}}

    for path in ("inside.txt", f"{remote_root}/inside.txt"):
        inside = await runtime._run_project_file_reader({"project_source": source, "path": path}, context)
        assert inside["content"] == "INSIDE_MARKER"

    for path in ("../outside.txt", remote_outside):
        escaped = await runtime._run_project_file_reader({"project_source": source, "path": path}, context)
        assert escaped["status"] == "failed"
        assert "within the project root" in escaped["error"]


@pytest.mark.asyncio
async def test_ssh_project_file_reader_rejects_symlink_outside_root(tmp_path: Path):
    root = tmp_path / "repo"
    root.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE_MARKER\n", encoding="utf-8")
    link = root / "linked.txt"
    try:
        link.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"Symlink creation is unavailable: {exc}")
    remote_root = _remote_path(root)
    runtime = _LocalRemoteShell()
    context = ToolExecutionContext(
        session_id="session",
        turn_id="turn",
        trace_id="trace",
        user_message="Read a project file",
        normalized_input="Read a project file",
        context_bundle={},
    )

    escaped = await runtime._run_project_file_reader(
        {"project_source": {"source_type": "ssh", "root_path": remote_root, "ssh": {"host": "localhost"}}, "path": "linked.txt"},
        context,
    )
    assert escaped["status"] == "failed"
    assert "remote_file_outside_project_root" in escaped["error"]


@pytest.mark.asyncio
async def test_ssh_code_review_bootstrap_honors_excluded_paths_in_source_info(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "inside.txt").write_text("inside\n", encoding="utf-8")
    (root / "excluded.txt").write_text("excluded\n", encoding="utf-8")
    remote_root = _remote_path(root)
    runtime = _LocalRemoteShell()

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

    monkeypatch.setattr(runtime, "_run_project_diff_reader", no_diff)
    context = ToolExecutionContext(
        session_id="ssh-bootstrap-session",
        turn_id="ssh-bootstrap-turn",
        trace_id="ssh-bootstrap-trace",
        user_message="Review the selected remote project.",
        normalized_input="review remote project",
        context_bundle={},
    )

    bootstrap = await runtime._build_code_review_bootstrap(
        {
            "source_type": "ssh",
            "root_path": remote_root,
            "ssh": {"host": "localhost"},
            "excluded_paths": ["generated/excluded.txt"],
            "max_depth": 3,
            "max_files": 20,
        },
        context,
    )

    assert bootstrap["ok"] is True
    assert {entry["name"] for entry in bootstrap["source_info"]["top_entries"]} == {"inside.txt"}
    assert {item["path"] for item in bootstrap["sample_files"]} == {"inside.txt"}


@pytest.mark.asyncio
async def test_ssh_project_tree_scanner_treats_excluded_names_literally(tmp_path: Path):
    remote_root, created_in_wsl = _create_ssh_tree_exclusion_project(tmp_path)
    runtime = _LocalRemoteShell()
    try:
        result = await runtime._run_project_tree_scanner(
            {
                "source_type": "ssh",
                "root_path": remote_root,
                "ssh": {"host": "localhost"},
                "excluded_paths": ["src/ignored[1].py"],
                "max_depth": 3,
                "max_files": 20,
            },
            ToolExecutionContext(
                session_id="ssh-tree-exclusion-session",
                turn_id="ssh-tree-exclusion-turn",
                trace_id="ssh-tree-exclusion-trace",
                user_message="Inspect the selected remote project.",
                normalized_input="inspect remote project",
                context_bundle={},
            ),
        )

        assert {item["path"] for item in result["sample_files"]} == {
            "inside.txt",
            "src/ignored1.py",
        }
    finally:
        _remove_ssh_tree_exclusion_project(remote_root, created_in_wsl)


@pytest.mark.asyncio
async def test_ssh_project_diff_reader_honors_excluded_paths(tmp_path):
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "generated").mkdir()
    (root / "src" / "visible.txt").write_text("before visible\n", encoding="utf-8")
    (root / "generated" / "ignored.txt").write_text("before excluded\n", encoding="utf-8")

    def run_git(*arguments):
        completed = subprocess.run(
            ["git", "-C", str(root), *arguments],
            capture_output=True,
            text=True,
            check=False,
        )
        assert completed.returncode == 0, completed.stderr or completed.stdout

    run_git("init", "--quiet")
    run_git("config", "user.name", "Code Review Test")
    run_git("config", "user.email", "code-review-test@example.invalid")
    run_git("add", ".")
    run_git("commit", "--quiet", "-m", "baseline")
    (root / "src" / "visible.txt").write_text("after visible\n", encoding="utf-8")
    (root / "generated" / "ignored.txt").write_text(
        "SECRET_EXCLUDED_SSH_DIFF_MARKER\n", encoding="utf-8"
    )

    runtime = _LocalRemoteShell()
    remote_root = _remote_path(root)
    result = await runtime._run_project_diff_reader(
        {
            "source_type": "ssh",
            "root_path": remote_root,
            "ssh": {"host": "localhost"},
            "excluded_paths": ["generated"],
        },
        ToolExecutionContext(
            session_id="ssh-diff-session",
            turn_id="ssh-diff-turn",
            trace_id="ssh-diff-trace",
            user_message="Review the selected remote project changes.",
            normalized_input="review remote project changes",
            context_bundle={},
        ),
    )

    assert "visible.txt" in "\n".join(result["status_lines"])
    assert "generated" not in "\n".join(result["status_lines"])
    assert "generated" not in result["diff_stat"]
    assert "generated" not in result["diff_text"]
    assert "SECRET_EXCLUDED_SSH_DIFF_MARKER" not in result["diff_text"]


@pytest.mark.asyncio
async def test_ssh_host_is_after_option_terminator():
    class CapturingRuntime(ToolRuntimeService):
        async def _run_subprocess(self, executable, args, *, timeout_seconds, cwd=None):
            self.invocation = (executable, args)
            return {"ok": True, "stdout": "", "stderr": "", "exit_code": 0}

    runtime = CapturingRuntime()
    source = ProjectSource(source_type="ssh", root_path="/srv/repo", ssh={"host": "-V"})
    await runtime._run_ssh_shell(source, "true", timeout_seconds=5)

    executable, args = runtime.invocation
    assert executable == "ssh"
    assert args[-3:] == ["--", "-V", "sh -lc true"]
