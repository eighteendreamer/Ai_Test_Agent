"""Read bounded model-stream labels from the existing Prometheus exposition."""
from src.application.observability.metrics import render
from tests.test_metrics_core import parse_samples


TOKENS = "qa_model_stream_completed_output_tokens_total"
OBSERVATIONS = "qa_model_stream_observations_total"
TTFT = "qa_model_stream_ttft_seconds"
RESPONSE = "qa_model_stream_response_seconds"
ACTIVE = "qa_model_calls_active"


def stream_metric(name, *, transport, source=None, outcome=None, text=None):
    labels = {"transport": transport}
    if source is not None:
        labels["source"] = source
    if outcome is not None:
        labels["outcome"] = outcome
    values = [value for metric, actual, value in parse_samples(render() if text is None else text)
        if metric == name and actual == labels]
    assert len(values) <= 1
    return values[0] if values else 0
