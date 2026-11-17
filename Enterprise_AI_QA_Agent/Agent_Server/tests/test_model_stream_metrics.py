"""Counters use the same completed-output eligibility as formal reports."""
from copy import deepcopy

import pytest

from src.application.model_clients.http_observation import ProviderCallObservation
from src.application.observability.metrics import render, reset_registry
from src.application.observability.model_stream_metrics import record_model_stream_metrics
from tests.model_stream_metrics_assertions import TOKENS, OBSERVATIONS, RESPONSE, TTFT, stream_metric
from tests.test_model_stream_performance import sample


@pytest.fixture(autouse=True)
def isolated_metrics():
    reset_registry()
    yield
    reset_registry()


def observed():
    observation = ProviderCallObservation("private-logical-identity", "openai_chat_completions")
    observation._attempt_sequence = 1
    return observation


@pytest.mark.parametrize("source", ["dto", "native_graph"])
def test_physical_observation_emits_once_and_never_mutates_native_measurements(source):
    observation, performance = observed(), sample()
    original = deepcopy(performance)
    labels = {"source": source, "transport": observation.transport}
    record_model_stream_metrics(observation, performance, source=source)
    first = render()
    record_model_stream_metrics(observation, performance, source=source)
    assert render() == first and performance == original
    assert stream_metric(TOKENS, **labels) == 3
    assert stream_metric(OBSERVATIONS, **labels, outcome="measured") == 1
    assert stream_metric(TTFT + "_sum", **labels) == pytest.approx(.25)
    assert stream_metric(RESPONSE + "_sum", **labels) == pytest.approx(1)
    assert "private-logical-identity" not in first
    # Logical ID is never a label or a process-global deduplication key. A new
    # physical observer is another attempt, including an explicit later retry.
    record_model_stream_metrics(observed(), performance, source=source)
    assert stream_metric(TOKENS, **labels) == 6


@pytest.mark.parametrize("options", [{"eof": False}, {"terminal": False}, {"attempts": 2}, {"usage": {}}])
def test_unconfirmed_output_counts_the_gap_and_never_exports_success_tokens(options):
    record_model_stream_metrics(observed(), sample(**options), source="dto")
    labels = {"source": "dto", "transport": "openai_chat_completions"}
    assert stream_metric(OBSERVATIONS, **labels, outcome="unconfirmed") == 1
    assert stream_metric(TOKENS, **labels) == 0
    assert stream_metric(RESPONSE + "_count", **labels) == 0


def test_native_decode_limitation_uses_the_existing_report_exclusion_rule():
    performance = sample()
    performance["limitations"].append("native_stream_decode_failed")
    record_model_stream_metrics(observed(), performance, source="native_graph")
    assert stream_metric(OBSERVATIONS, source="native_graph", transport="openai_chat_completions", outcome="unconfirmed") == 1
    assert stream_metric(TOKENS, source="native_graph", transport="openai_chat_completions") == 0


def test_measured_zero_and_tool_only_stream_keep_distinct_missing_ttft():
    record_model_stream_metrics(observed(), sample(usage={"completion_tokens": 0}, text=False), source="dto")
    labels = {"source": "dto", "transport": "openai_chat_completions"}
    assert stream_metric(OBSERVATIONS, **labels, outcome="measured") == 1
    assert stream_metric(TOKENS, **labels) == 0
    assert stream_metric(RESPONSE + "_count", **labels) == 1
    assert stream_metric(TTFT + "_count", **labels) == 0


def test_absent_physical_request_does_not_create_stream_metrics():
    observation = ProviderCallObservation("fake-model", "openai_chat_completions")
    record_model_stream_metrics(observation, sample(), source="dto")
    assert render() == "" and not observation.stream_metrics_recorded


def test_unknown_transport_is_bounded_without_endpoint_or_identity_labels():
    observation = observed()
    observation.transport = "private-model-and-endpoint"
    record_model_stream_metrics(observation, sample(), source="dto")
    assert "private-model-and-endpoint" not in render()
    assert stream_metric(TOKENS, source="dto", transport="other") == 3
