"""Project original stage-relative completions into fixed disjoint windows."""
import math
from fractions import Fraction


def summarize_completion_windows(stage, samples, *, window_seconds):
    from .ai_stream_metrics import summarize_ai_stream_batch

    # No upstream counterpart (checked: original ai_stream_metrics/stage,
    # performance report and local AI/soak course): request settlement cohorts
    # need stage-relative timestamps; SDK TTFT alone cannot locate a window.
    timings = stage.sample_timings
    if (timings is None or len(timings) != len(samples)
            or len({row.sample_id for row in timings}) != len(timings)
            or {row.sample_id for row in timings} != {row.sample_id for row in samples}):
        raise ValueError("AI completion windows require every original sample timing")
    size, total = window_seconds * 1000, stage.observation_window_ms
    if not math.isfinite(size) or size < math.ulp(total):
        raise ValueError("AI completion window bounds cannot be represented at the original clock precision")
    unit = Fraction(size)
    count = max(1, math.ceil(Fraction(total) / unit))
    buckets = {}
    original = {sample.sample_id: sample for sample in samples}
    for row in timings:
        sample = original[row.sample_id]
        if (row.started_ms > row.completed_ms or row.completed_ms > total
                or sample.performance is not None and sample.performance.response_total_ms is not None
                    and sample.performance.response_total_ms > row.completed_ms - row.started_ms + 1e-6):
            raise ValueError("AI completion timing differs from its original request")
        index = min(count-1, int(Fraction(row.completed_ms) / unit))
        buckets.setdefault(index, []).append(sample.model_dump(mode="json"))
    windows, following = [], 0

    def append(first, length, values):
        start, end = float(first*unit), min(total, float((first+length)*unit))
        windows.append({"index": first, "window_count": length, "start_ms": start, "end_ms": end,
            "ai_stream": summarize_ai_stream_batch({"schema_version": 1,
                "observation_window_ms": end-start, "samples": values}, completion_window=True)})

    for index in sorted(buckets):
        if index > following:
            append(following, index-following, [])
        append(index, 1, buckets[index])
        following = index+1
    if following < count:
        append(following, count-following, [])
    return windows
