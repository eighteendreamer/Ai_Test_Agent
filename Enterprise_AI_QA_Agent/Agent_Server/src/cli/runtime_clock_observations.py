"""Collect read-only Redis/PostgreSQL clock observations; not a recovery gate."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import json
from pathlib import Path
import sys

from src.runtime.runtime_clock_observations import (
    sample_runtime_clocks, summarize_clock_observations, validate_clock_observation_options,
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True,
        help="New JSONL file; its .summary.json companion must also be absent")
    parser.add_argument("--duration-seconds", type=float, default=30)
    parser.add_argument("--interval-seconds", type=float, default=.05)
    parser.add_argument("--tolerance-ms", type=float, default=100,
        help="Observation uncertainty allowance, not a release or lease policy")
    args = parser.parse_args()
    try:
        validate_clock_observation_options(duration_seconds=args.duration_seconds,
            interval_seconds=args.interval_seconds, tolerance_ms=args.tolerance_ms)
        summary_path = args.output.with_suffix(".summary.json")
        if args.output == summary_path:
            raise ValueError("Raw and summary clock observations need distinct paths")
        if args.output.exists() or summary_path.exists():
            raise FileExistsError("Clock observation output already exists")
        # Connection settings never appear in either report or error output.
        from redis import Redis
        from src.core.config import get_settings
        from src.infrastructure.postgres_runtime import postgres_connect

        settings = get_settings()

        @contextmanager
        def open_postgres_cursor():
            with postgres_connect(settings) as connection, connection.cursor() as cursor:
                yield cursor

        with args.output.open("x", encoding="utf-8") as output:
            client = Redis.from_url(settings.database.redis_url, decode_responses=True,
                socket_timeout=5, socket_connect_timeout=5)
            try:
                records = sample_runtime_clocks(client, open_postgres_cursor, output,
                    duration_seconds=args.duration_seconds, interval_seconds=args.interval_seconds)
            finally:
                client.close()
        report = summarize_clock_observations(records, tolerance_ms=args.tolerance_ms)
        with summary_path.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2)
        print(json.dumps(report))
    except Exception as exc:
        print(f"runtime_clock_observations_failed error_type={type(exc).__name__}", file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()
