"""Read one maintenance receipt and its Memory row without initializing stores."""
from __future__ import annotations

import argparse
import asyncio
import sys

from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True, help="Exact maintenance operation identity; no retry is authorized")
    args = parser.parse_args()
    try:
        store = PostgresVectorMemoryStore(get_settings())
        report = asyncio.run(store.reconcile_embedding_backfill(args.operation_id))
        print(report.model_dump_json())
    except Exception as exc:
        # A validation error can include private receipt/source values.
        print(f"memory_embedding_backfill_reconciliation_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
