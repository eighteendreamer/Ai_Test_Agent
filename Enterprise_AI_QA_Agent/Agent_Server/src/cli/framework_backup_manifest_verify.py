"""Verify a local multi-store backup manifest without contacting services."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import sys

from src.core.log_format import configure_logging
from src.runtime.framework_backup_manifest import audit_backup_manifest


async def execute(manifest: Path, *, require_quiescence: bool = False) -> dict[str, object]:
    audit = audit_backup_manifest(manifest, require_quiescence=require_quiescence)
    result = audit.model_dump(mode="json")
    result["manifest_id"] = audit.manifest_id
    result["manifest_sha256"] = audit.manifest_sha256
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="Local backup manifest JSON")
    parser.add_argument("--require-quiescence", action="store_true",
        help="Fail unless the manifest carries verified schema v3 quiescence evidence")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args.manifest, require_quiescence=args.require_quiescence)), sort_keys=True))
    except Exception as exc:
        print(f"framework_backup_manifest_verify_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
