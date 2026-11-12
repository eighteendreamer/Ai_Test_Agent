"""Apply one original completed case embedding response without provider or job replay."""
from __future__ import annotations

import argparse
import asyncio
import json
import sys

from src.core.config import get_settings
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore


async def _run(args):
    store = PostgresTestCaseEmbeddingStore(get_settings())
    updated = await store.apply_saved_response(args.task_id) if args.execute else 0
    report = await store.reconcile_application(args.task_id)
    return {"execute": args.execute, "updated": updated, "observation": report.model_dump(mode="json")}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id", required=True, help="Exact existing job identity")
    parser.add_argument("--execute", action="store_true", help="Apply the original saved response; default is read-only preview")
    args = parser.parse_args()
    try:
        print(json.dumps(asyncio.run(_run(args)), ensure_ascii=False))
    except Exception as exc:
        print(f"case_embedding_receipt_application_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
