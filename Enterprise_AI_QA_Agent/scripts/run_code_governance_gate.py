"""Run the project's deterministic code-governance runtime from CI."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SERVER_ROOT = PROJECT_ROOT / "Agent_Server"
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from src.modes.code_review_mode.governance.runtime import CodeGovernanceRuntime


def parse_arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", default=".", help="Local project root")
    parser.add_argument("--commit-range", default="")
    parser.add_argument("--run-external-scanners", action="store_true")
    parser.add_argument("--external-scanners", default="")
    parser.add_argument("--minimum-score", type=int, default=80)
    parser.add_argument("--max-high-findings", type=int, default=2)
    parser.add_argument("--report-json", type=Path, default=Path("governance-report.json"))
    parser.add_argument("--report-markdown", type=Path, default=Path("governance-report.md"))
    return parser.parse_args()


async def run(arguments: argparse.Namespace) -> dict:
    if arguments.commit_range.strip().startswith("-"):
        raise ValueError("commit range must not contain Git options")
    root = Path(arguments.project).expanduser().resolve()
    scanner_names = [
        item.strip()
        for item in arguments.external_scanners.split(",")
        if item.strip()
    ]
    payload = {
        "project_source": {
            "source_type": "local",
            "root_path": str(root),
            "project_name": root.name,
            "commit_range": arguments.commit_range,
        },
        "commit_range": arguments.commit_range,
        "run_external_scanners": arguments.run_external_scanners,
        "external_scanners": scanner_names,
        "policy": {
            "minimum_score": arguments.minimum_score,
            "max_high_findings": arguments.max_high_findings,
        },
    }
    return await CodeGovernanceRuntime(workspace_root=root).handle(payload, None)


def main() -> int:
    arguments = parse_arguments()
    try:
        result = asyncio.run(run(arguments))
    except Exception as exc:
        result = {
            "status": "failed",
            "ok": False,
            "summary": f"Code governance runner failed: {type(exc).__name__}",
            "approval_decision": "blocked",
        }

    report = result.get("report_json")
    if not isinstance(report, dict):
        report = result
    markdown = str(result.get("report_markdown") or result.get("summary") or "")
    arguments.report_json.parent.mkdir(parents=True, exist_ok=True)
    arguments.report_markdown.parent.mkdir(parents=True, exist_ok=True)
    arguments.report_json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    arguments.report_markdown.write_text(markdown, encoding="utf-8")
    scanner_runs = result.get("scanner_runs") or []
    complete = bool(result.get("ok")) and all(
        item.get("status") == "completed" for item in scanner_runs
    )
    print(json.dumps({
        "status": result.get("status"),
        "ok": complete,
        "approval_decision": result.get("approval_decision"),
        "report_json": str(arguments.report_json),
        "report_markdown": str(arguments.report_markdown),
    }, ensure_ascii=False))
    return 0 if complete else 1


if __name__ == "__main__":
    raise SystemExit(main())
