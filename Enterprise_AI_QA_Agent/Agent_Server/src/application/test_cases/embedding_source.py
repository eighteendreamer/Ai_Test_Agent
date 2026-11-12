"""The existing case-to-embedding projection, shared with transaction validation."""
import json


def case_embedding_text(case, version) -> str:
    payload = {
        "case_key": case.case_key,
        "title": case.title,
        "mode_key": case.mode_key,
        "case_type": case.case_type,
        "priority": case.priority,
        "preconditions": version.preconditions,
        "steps": [
            {"order": step.order, "kind": step.kind, "action": step.action, "expected": step.expected}
            for step in version.steps
        ],
        "assertions": [
            {"kind": item.kind, "target": item.target, "operator": item.operator,
                "expected": item.expected, "description": item.description}
            for item in version.assertions
        ],
        "cleanup": version.cleanup,
        # Values may contain credentials; preserve the original keys-only projection.
        "test_data_keys": sorted(str(key) for key in version.test_data),
    }
    if version.content_json is not None:
        payload["content_keys"] = sorted(version.content_json)
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))[:8000]


def case_embedding_environment(test_data: dict) -> str:
    value = test_data.get("environment")
    if isinstance(value, str) and value.strip():
        return value.strip()[:120]
    return "any"
