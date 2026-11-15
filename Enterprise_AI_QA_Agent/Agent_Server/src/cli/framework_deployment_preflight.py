"""Verify release bytes and backup quiescence without starting services."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from src.core.log_format import configure_logging
from src.runtime.framework_deployment_preflight import run_deployment_preflight


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", type=Path, required=True, help="Installed project root")
    parser.add_argument("--release-store", type=Path, required=True)
    parser.add_argument("--release-reference", type=Path, required=True)
    parser.add_argument("--backup-manifest", type=Path, required=True,
        help="v3 manifest with hash-bound quiescence evidence")
    parser.add_argument("--require-retention-complete", action="store_true",
        help="Require the manifest's read-only retention audit to be complete")
    args = parser.parse_args()
    configure_logging()
    try:
        reference = json.loads(args.release_reference.read_text(encoding="utf-8-sig"))
        report = run_deployment_preflight(
            args.project, args.release_store, reference, args.backup_manifest,
            require_retention_complete=args.require_retention_complete,
        )
        print(json.dumps(report.model_dump(mode="json"), sort_keys=True))
    except Exception as exc:
        print(f"framework_deployment_preflight_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
