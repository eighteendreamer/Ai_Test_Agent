"""Inspect one historical Memory replica receipt/source; never contact Redis."""
from __future__ import annotations

import argparse
import asyncio
import sys

from src.core.config import get_settings
from src.infrastructure.postgres_vector_memory_store import PostgresVectorMemoryStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--operation-id", required=True,
        help="Exact replica operation identity; no Redis target check, retry or repair is authorized")
    args = parser.parse_args()
    try:
        store = PostgresVectorMemoryStore(get_settings())
        report = asyncio.run(store.reconcile_vector_replica(args.operation_id))
        print(report.model_dump_json())
    except Exception as exc:
        # Driver/validation errors can carry private source or target material.
        print(f"memory_vector_replica_reconciliation_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
