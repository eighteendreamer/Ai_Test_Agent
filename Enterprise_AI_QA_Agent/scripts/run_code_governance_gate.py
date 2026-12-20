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


def ci_report(result: dict) -> dict:
    """Only publish aggregate facts. Scanner output and source excerpts stay local."""
    runs = []
    for item in result.get("scanner_runs") or []:
        scanner = item.get("scanner")
        status = item.get("status")
        runs.append({
            "scanner": scanner if scanner in ("semgrep", "gitleaks", "bandit", "pip-audit", "npm-audit") else "unknown",
            "status": status if status in ("completed", "failed", "skipped") else "failed",
        })
    decision = result.get("approval_decision")
    if decision not in ("pass", "warning", "blocked"):
        decision = "blocked"
    status = "completed" if result.get("status") == "completed" else "failed"
    score = result.get("risk_score") or {}
    level = score.get("level")
    value = score.get("score")
    metrics = result.get("metrics") or {}
    counts = {
        key: metrics[key] for key in (
            "changed_file_count", "finding_count", "blocking_candidate_count",
            "scanner_run_count", "scanner_completed_count", "scanner_skipped_count", "scanner_failed_count",
        ) if type(metrics.get(key)) is int and metrics[key] >= 0
    }
    return {
        "status": status,
        "ok": (status == "completed" and result.get("ok") is True and decision != "blocked"
               and all(item["status"] == "completed" for item in runs)),
        "approval_decision": decision,
        "risk_score": {
            "score": value if type(value) is int else None,
            "level": level if level in ("LOW", "MEDIUM", "HIGH", "CRITICAL") else None,
        },
        "metrics": counts,
        "scanner_runs": runs,
    }


def main() -> int:
    arguments = parse_arguments()
    try:
        result = asyncio.run(run(arguments))
    except Exception as exc:
        print(f"Code governance runner failed: {type(exc).__name__}", file=sys.stderr)
        result = {
            "status": "failed",
            "ok": False,
            "approval_decision": "blocked",
        }

    report = ci_report(result)
    markdown = "\n".join([
        "# Code governance",
        "",
        f"Gate {'passed' if report['ok'] else 'failed'}",
        f"- Policy decision: {report['approval_decision']}",
        f"- Score: {report['risk_score']['score']}",
        *(f"- {key}: {value}" for key, value in report["metrics"].items()),
        *(f"- {item['scanner']}: {item['status']}" for item in report["scanner_runs"]),
        "",
    ])
    arguments.report_json.parent.mkdir(parents=True, exist_ok=True)
    arguments.report_markdown.parent.mkdir(parents=True, exist_ok=True)
    arguments.report_json.write_text(
        json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False),
        encoding="utf-8",
    )
    arguments.report_markdown.write_text(markdown, encoding="utf-8")
    print(json.dumps({
        "status": report["status"],
        "ok": report["ok"],
        "approval_decision": report["approval_decision"],
    }, ensure_ascii=False))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
