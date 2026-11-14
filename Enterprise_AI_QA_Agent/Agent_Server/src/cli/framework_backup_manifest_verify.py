"""Verify a local multi-store backup manifest without contacting services."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import sys

from src.core.log_format import configure_logging
from src.runtime.framework_backup_manifest import verify_backup_manifest


async def execute(manifest: Path) -> dict[str, object]:
    verified = verify_backup_manifest(manifest)
    digest = hashlib.sha256(Path(manifest).read_bytes()).hexdigest()
    return {"manifest_id": verified.manifest_id, "manifest_sha256": digest, "verified": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="Local backup manifest JSON")
    args = parser.parse_args()
    configure_logging()
    try:
        print(json.dumps(asyncio.run(execute(args.manifest)), sort_keys=True))
    except Exception as exc:
        print(f"framework_backup_manifest_verify_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
