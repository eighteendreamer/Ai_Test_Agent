"""Observe one case embedding job, source and vector in a single read-only snapshot."""
from __future__ import annotations

import argparse
import asyncio
import sys

from src.core.config import get_settings
from src.infrastructure.postgres_test_case_embedding_store import PostgresTestCaseEmbeddingStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--task-id", required=True, help="Exact existing job identity; no retry or apply is authorized")
    args = parser.parse_args()
    try:
        report = asyncio.run(PostgresTestCaseEmbeddingStore(get_settings()).reconcile_application(args.task_id))
        print(report.model_dump_json())
    except Exception as exc:
        print(f"case_embedding_reconciliation_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
