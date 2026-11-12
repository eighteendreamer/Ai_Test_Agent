"""Inspect one frozen page source and its embedding evidence without writes."""
from __future__ import annotations

import argparse
import asyncio
import sys

from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--memory-id", required=True, help="Exact page Memory identity; this command cannot retry or repair")
    args = parser.parse_args()
    try:
        store = PostgresVectorMemoryStore(get_settings())
        report = asyncio.run(store.reconcile_page_memory(args.memory_id))
        print(report.model_dump_json())
    except Exception as exc:
        # Validation and driver errors may include private page/receipt values.
        print(f"page_memory_reconciliation_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
