"""Aggregate existing stream observations, without creating execution facts."""
import logging
from typing import Literal

from src.application.observability import business_metrics
from src.application.performance.ai_stream_metrics import summarize_ai_stream_batch


logger = logging.getLogger(__name__)
_TRANSPORTS = frozenset({"openai_chat_completions", "openai_responses", "anthropic_messages", "google_gemini_generate_content"})


def record_model_stream_metrics(observation, performance, *, source: Literal["dto", "native_graph"]):
    # Existing batch projection owns completed-output eligibility (including
    # missing native usage, terminal/EOF and decoded-wire limitations). The
    # original per-HTTP observer owns local once-only emission; evidence reads
    # and repeated snapshots must never create another observed physical call.
    if observation.stream_metrics_recorded or not observation.request_attempt_count:
        return
    if source not in {"dto", "native_graph"}:
        raise ValueError("Unsupported model stream metric source")
    summary = summarize_ai_stream_batch({"schema_version": 1, "observation_window_ms": None,
        "samples": [{"sample_id": "observed", "outcome": "complete", "performance": performance}]})
    measured = summary["measured_complete_count"] == 1
    labels = {"transport": observation.transport if observation.transport in _TRANSPORTS else "other", "source": source}
    business_metrics.model_stream_observations_total().labels(**labels,
        outcome="measured" if measured else "unconfirmed").inc()
    if measured:
        business_metrics.model_stream_completed_output_tokens_total().labels(**labels).inc(summary["completed_output_tokens"])
        business_metrics.model_stream_response_seconds().labels(**labels).observe(summary["response_total_ms"]["p50"] / 1000)
        if summary["ttft_ms"]["count"]:
            business_metrics.model_stream_ttft_seconds().labels(**labels).observe(summary["ttft_ms"]["p50"] / 1000)
    observation.stream_metrics_recorded = True
    logger.info("model_stream_metrics_recorded", extra={"operation_id": "model_stream_metrics:" + source,
        "request_count": 1, "result_count": int(measured)})
