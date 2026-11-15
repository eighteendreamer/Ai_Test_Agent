"""Audit backup checkpoint retention dependencies without deleting anything."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from src.core.log_format import configure_logging
from src.runtime.framework_backup_retention_audit import audit_backup_retention


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(audit_backup_retention(args.manifest).model_dump(mode="json"), sort_keys=True))
    except Exception as exc:
        print(f"framework_backup_retention_audit_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
