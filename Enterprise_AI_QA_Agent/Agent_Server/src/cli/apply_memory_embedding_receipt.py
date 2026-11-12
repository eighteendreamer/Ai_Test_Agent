"""Apply one saved maintenance embedding response; never invoke a provider."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore


async def _run(args):
    store = PostgresVectorMemoryStore(get_settings())
    updated = 0
    if args.execute:
        receipt = await store.get_embedding_backfill_operation(args.operation_id)
        if receipt is None:
            raise ValueError("Saved maintenance response is not recorded")
        # Only the original transaction gate can authorize this application.
        # A read model, CLI flag or cached response never replaces that gate.
        updated = await store.apply_embedding_backfill([receipt])
    observation = await store.reconcile_embedding_backfill(args.operation_id)
    return {"execute": args.execute, "updated": updated, "observation": observation.model_dump(mode="json")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True, help="Exact maintenance operation identity")
    parser.add_argument("--execute", action="store_true", help="Apply the existing completed response; default is read-only preview")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(_run(args)), ensure_ascii=False))
    except Exception as exc:
        # Driver/validation exception text can contain private source material.
        print(f"memory_embedding_receipt_application_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
