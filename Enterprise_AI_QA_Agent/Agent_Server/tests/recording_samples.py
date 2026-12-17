"""Frozen recorder inputs, following test_framework_dependencies' Git byte checks."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[2]
BASE = "Enterprise_AI_QA_Agent/docs/upgrade_2026-10-03"
SAMPLES = {
    "draft_session": ("fac838b6a0ce77534354057dd38009fa023a58e4",
        "p0-recording-draft-route-http-verified/pg-session.json",
        "35156e2142e56a5e200a20f84adaf609e9b0fe73390f42463b0d1a3956748e28"),
    "draft_events": ("fac838b6a0ce77534354057dd38009fa023a58e4",
        "p0-recording-draft-route-http-verified/pg-events.json",
        "1d2d5100e23abd65de1dba8e5ed9136678d3c4950601b2a65abd3fc03559060d"),
}


def recording_bytes(name: str) -> bytes:
    revision, path, expected = SAMPLES[name]
    raw = subprocess.run(["git", "show", f"{revision}:{BASE}/{path}"],
                         cwd=ROOT, capture_output=True, check=True).stdout
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"Recording sample digest mismatch: {name} at {revision}")
    return raw


def recording_json(name: str):
    return json.loads(recording_bytes(name))
