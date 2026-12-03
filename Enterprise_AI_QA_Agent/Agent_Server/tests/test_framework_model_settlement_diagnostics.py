"""Separate the two existing rejection predicates seen in the CLI failure."""
from datetime import datetime, timedelta, timezone

import pytest

from src.schemas.framework_model_call import (
    FrameworkModelCallRecord, FrameworkModelObject, FrameworkModelResponseObservation, response_observation_id,
)
from tests.test_framework_model_calls import intent


def settlement(*, mismatch=False, reversed_time=False):
    now = datetime(2026, 12, 3, tzinfo=timezone.utc)
    request = intent()
    response = FrameworkModelObject(storage_uri="rustfs://fixture/response.json", sha256="a" * 64, size_bytes=1)
    identity = response_observation_id("binding", request.attempt_id, "langchain_messages", response.sha256)
    observation = FrameworkModelResponseObservation(observation_id="b" * 64 if mismatch else identity,
        response=response, response_kind="langchain_messages", observed_at=now)
    return dict(schema_version=3, binding_id="binding", intent=request,
        owner_epoch=1, owner_task_id="task", owner_attempt_id="attempt", phase="completed",
        created_at=now-timedelta(seconds=1), started_at=now-timedelta(seconds=1),
        settled_at=now-timedelta(microseconds=1) if reversed_time else now,
        settled_response_id=observation.observation_id, response_observations=[observation])


def test_equal_observation_and_settlement_times_remain_valid():
    call = FrameworkModelCallRecord.model_validate(settlement())
    assert call.settled_at == call.response_observations[0].observed_at


@pytest.mark.parametrize("change,reason", [
    ({"reversed_time": True}, "precedes its original observation"),
    ({"mismatch": True}, "identity differs from its original observation"),
])
def test_settlement_rejection_identifies_time_or_identity_without_relaxing_it(change, reason):
    with pytest.raises(ValueError, match=reason):
        FrameworkModelCallRecord.model_validate(settlement(**change))
