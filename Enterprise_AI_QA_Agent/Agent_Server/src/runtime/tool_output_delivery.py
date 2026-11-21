"""Keep native return evidence separate from its atomically settled delivery."""
import hashlib
import json

from src.infrastructure.storage_utils import make_json_safe
from src.schemas.tool_job import ToolOutputDelivery, ToolOutputObservation


DELIVERY_KEY = "tool_output_delivery"
OBSERVATION_KEY = "tool_output_observation"


def tool_output_hash(output):
    return hashlib.sha256(json.dumps(make_json_safe(output), ensure_ascii=False, sort_keys=True,
        allow_nan=False, separators=(",", ":")).encode("utf-8")).hexdigest()


def delivery_metadata(job, *, expected_output, expected_observation, output_payload, status, artifact_count):
    """Called under the original store CAS; never replace original return facts.

    Counterparts: observe_job_output's durable return, settle_job_output's CAS,
    case-effect evidence's immutable observation and the artifact path rewriter.
    A changed delivery needs its own proof, not a new handler-return timestamp.
    """
    observation = ToolOutputObservation.model_validate(expected_observation)
    if observation.output_hash != tool_output_hash(expected_output):
        raise ValueError("Original returned output differs before delivery settlement")
    output_hash = tool_output_hash(output_payload)
    if output_hash == observation.output_hash:
        return {}
    value = {"version": "tool-output-delivery-v1", "scope": "tool_output_delivery_only",
        "execution_authority": False, "tool_job_id": job.id, "session_id": job.session_id,
        "turn_id": job.turn_id, "call_id": job.call_id, "tool_key": job.tool_key,
        "status": status.value, "artifact_count": artifact_count,
        "source_observation_sha256": tool_output_hash(expected_observation),
        "source_output_sha256": observation.output_hash, "output_sha256": output_hash}
    receipt = ToolOutputDelivery(**value, sha256=tool_output_hash(value))
    return {DELIVERY_KEY: receipt.model_dump(mode="json")}


def validate_tool_output_observation(job):
    """Validate either the unchanged legacy return or its explicit delivery proof."""
    observation = ToolOutputObservation.model_validate(job.metadata.get(OBSERVATION_KEY))
    output_hash = tool_output_hash(job.output_payload)
    raw = job.metadata.get(DELIVERY_KEY)
    try:
        if raw is None:
            if observation.output_hash != output_hash:
                raise ValueError("Returned output changed without a delivery proof")
        else:
            receipt = ToolOutputDelivery.model_validate(raw)
            if (raw.get("execution_authority") is not False
                or receipt.sha256 != tool_output_hash(receipt.model_dump(mode="json", exclude={"sha256"}))
                or any(getattr(receipt, field) != getattr(job, field) for field in (
                    "session_id", "turn_id", "call_id", "tool_key", "artifact_count"))
                or receipt.tool_job_id != job.id or receipt.status != job.status.value
                or receipt.source_observation_sha256 != tool_output_hash(job.metadata[OBSERVATION_KEY])
                or receipt.source_output_sha256 != observation.output_hash
                or receipt.output_sha256 != output_hash
                or receipt.output_sha256 == receipt.source_output_sha256):
                raise ValueError("Delivered output differs from its original return and settlement")
    except (ValueError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f"ToolJob {job.id} output no longer matches its returned-output checkpoint or delivery proof") from exc
    return observation
