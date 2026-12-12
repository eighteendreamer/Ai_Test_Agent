"""Read-only clock evidence, independent of lease and recovery authority."""
from __future__ import annotations

from datetime import datetime, timezone
import json
import math
from time import perf_counter_ns, sleep, time_ns


def _finite_number(value, *, minimum=0, inclusive=True):
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError("Clock observation option must be a finite number")
    if value < minimum or (not inclusive and value == minimum):
        raise ValueError("Clock observation option is outside its allowed range")
    return value


def validate_clock_observation_options(*, duration_seconds, interval_seconds, tolerance_ms):
    _finite_number(duration_seconds, inclusive=False)
    _finite_number(interval_seconds, inclusive=False)
    _finite_number(tolerance_ms)


def _clock_values(row):
    for name in ("start_steady_ns", "end_steady_ns", "host_ns"):
        if type(row.get(name)) is not int or row[name] < 0:
            raise ValueError(f"Clock observation has invalid {name}")
    if row["end_steady_ns"] < row["start_steady_ns"]:
        raise ValueError("Clock observation end precedes its start")
    clock = row.get("redis_time")
    if (not isinstance(clock, (list, tuple)) or len(clock) != 2
            or any(type(value) is not int for value in clock)
            or clock[0] < 0 or not 0 <= clock[1] < 1_000_000):
        raise ValueError("Clock observation has invalid Redis time")
    value = row.get("postgres_time")
    if not isinstance(value, str):
        raise ValueError("Clock observation has invalid PostgreSQL time")
    observed = datetime.fromisoformat(value)
    if observed.tzinfo is None or observed.utcoffset() is None:
        raise ValueError("Clock observation PostgreSQL time must include a timezone")
    delta = observed - datetime(1970, 1, 1, tzinfo=timezone.utc)
    postgres_ns = ((delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds) * 1000
    return {"redis": (clock[0] * 1_000_000 + clock[1]) * 1000, "postgres": postgres_ns}


def summarize_clock_observations(records, *, tolerance_ms=100):
    """Bound each service interval by the complete host request brackets.

    A long response alone is not a clock jump. Neither the host wall clock nor
    any service clock becomes authoritative; anomalies describe observations.
    """
    # No upstream counterpart (checked: §681 raw probes, resource lease
    # diagnostics): use complete request brackets to retain read uncertainty.
    tolerance_ns = int(_finite_number(tolerance_ms) * 1_000_000)
    anomalies, previous, previous_clocks = [], None, None
    count = 0
    for count, row in enumerate(records, start=1):
        clocks = _clock_values(row)
        if previous is not None:
            lower = row["start_steady_ns"] - previous["end_steady_ns"]
            upper = row["end_steady_ns"] - previous["start_steady_ns"]
            if lower < 0:
                raise ValueError("Clock observation intervals overlap or are out of order")
            for service in ("redis", "postgres"):
                elapsed = clocks[service] - previous_clocks[service]
                direction, excess = ("forward", elapsed - upper) if elapsed > upper else ("backward", lower - elapsed)
                if excess > tolerance_ns:
                    anomalies.append({
                        "sample_index": count - 1, "service": service, "direction": direction,
                        "server_delta_ns": elapsed, "elapsed_lower_ns": lower,
                        "elapsed_upper_ns": upper, "excess_ns": excess,
                    })
        previous, previous_clocks = row, clocks
    return {"schema_version": 1, "scope": "read_only_clock_observations", "sample_count": count,
        "compared_intervals": max(0, count - 1), "tolerance_ns": tolerance_ns, "anomalies": anomalies}


def sample_runtime_clocks(redis_client, open_postgres_cursor, output, *,
        duration_seconds=30, interval_seconds=.05):
    """Keep original samples even when a later read fails; never modify clocks."""
    validate_clock_observation_options(duration_seconds=duration_seconds,
        interval_seconds=interval_seconds, tolerance_ms=0)
    records = []
    deadline = perf_counter_ns() + int(duration_seconds * 1_000_000_000)
    while perf_counter_ns() < deadline:
        started = perf_counter_ns()
        redis_time = redis_client.time()
        # A long-lived read transaction can hold up concurrent checkpoint
        # index creation. Release it before file I/O and the next interval.
        with open_postgres_cursor() as postgres_cursor:
            postgres_cursor.execute("SET TRANSACTION READ ONLY")
            postgres_cursor.execute("SELECT clock_timestamp() AS observed_at")
            postgres_time = postgres_cursor.fetchone()["observed_at"]
        row = {"start_steady_ns": started, "end_steady_ns": perf_counter_ns(),
            "host_ns": time_ns(), "redis_time": redis_time, "postgres_time": postgres_time.isoformat()}
        output.write(json.dumps(row) + "\n")
        output.flush()
        records.append(row)
        sleep(interval_seconds)
    return records
