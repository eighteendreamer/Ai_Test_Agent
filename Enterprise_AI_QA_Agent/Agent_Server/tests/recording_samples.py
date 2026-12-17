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
    "response_events": ("4e35de244d51705a777f1021578e6d01113126c3",
        "p0-recording-response-python-fixed/cdp-attach/response-dom/pg-events.json",
        "afcc2422977c9bff83fe20a902240a87020676a956aca8a7e50d1403b093c8e1"),
    "frame_events": ("0d04651460f15ad9e0ac4c819fa3fa1b063bf201",
        "p0-recording-knowledge-reproduction-python/cdp-attach/nested-frame/pg-events.json",
        "5d0df60b2c7b56533b956a52121ed58a95cd3623cc7861501547dad583084acb"),
    "truncated_events": ("4e35de244d51705a777f1021578e6d01113126c3",
        "p0-recording-response-final-python/cdp-attach/response-limit/pg-events.json",
        "7d04018a59a19d1abb50819bbe7d7de461e171260d6e61ead71a5a06dcdcaffd"),
    "scope_events": ("a990163a5a3f9fbcba8de895c5fc5571ad0ffcd3",
        "p0-recording-scopes-product-first/cdp-attach/nested-frame/events.json",
        "1c6943b4a53dce4cf8c6be983078fe77564598304f119c8ef435dc15a51cb1db"),
    "scope_pg_events": ("a990163a5a3f9fbcba8de895c5fc5571ad0ffcd3",
        "p0-recording-scopes-product-first/cdp-attach/nested-frame/pg-events.json",
        "37f862efda6b12177b7e647cfa49524e9a1b5354930c94878e6d788dbd8035e6"),
    "scope_receipt": ("a990163a5a3f9fbcba8de895c5fc5571ad0ffcd3",
        "p0-recording-scopes-product-first/cdp-attach/nested-frame/receipt.json",
        "3ff44ed94713de666d9782351f98c18c9f751efd92204be44006a24faa9e9ac3"),
    "cache_deliveries": ("5711b37e79b010e3021d9de31b58753460df7bff",
        "p0-recording-lifecycle-cache-storage/cdp-attach/cache-back/scoped-deliveries.json",
        "28502ff6ac5df5133e7eb526d85b2862ec96045e18f4cdda01b0f7fd26f0335a"),
    "knowledge_detail": ("6502b741e34a5ff78a30530efe3313e627bd017a",
        "p5-recording-knowledge-verified/formal-id/pg-recording-detail.json",
        "9bcc4325bdde3fea1292f1869fea059c335db2d6fa50ff82f78f6c9b26535295"),
    "scene_draft": ("cc2d74f57831895265894bf2edff99e08448369e",
        "p5-recording-scene-product-complete/formal-draft.json",
        "60c05d4a51adf1194487e34d90eddab6e7ffc619a8fd065febdc1a39c1b8ab30"),
    "agent_execution": ("f2ba964ebfcd138aea05eca260c84640b3476dc0",
        "p0-recording-agent-required-production/postgres-execution.json",
        "ee6193620cc4a4c0a15081462b749e526f5d43ae274cf6da733eaa50bd9e084b"),
    "agent_run": ("f2ba964ebfcd138aea05eca260c84640b3476dc0",
        "p0-recording-agent-required-production/run-after-worker.json",
        "64846bb8ec386399e2939d6a8b5d1247722aa02345d69595ffc2d63820ab1a5b"),
    "agent_recording": ("f2ba964ebfcd138aea05eca260c84640b3476dc0",
        "p0-recording-agent-required-production/recording.json",
        "72e2135c5a265e9e6a18ab8b5d8439a41865bfc81a05acebb6da4b99bc8afdd7"),
    "drain_events": ("bd972911609d5ab786e3898832dec0d85eb380be",
        "p0-recording-drain-product-final/settled/pg-events-final.json",
        "c30aa3ef5126c682244fb987f2109578c80b266ef31cd6abba1e1788b8641176"),
    "scene_create": ("cc2d74f57831895265894bf2edff99e08448369e",
        "p5-recording-scene-product-first/scene-create-http.json",
        "853cdc4a7b026b482afb4c3aed66cc14a5159daf66553439c649ca4c24908c82"),
    "scene_version": ("cc2d74f57831895265894bf2edff99e08448369e",
        "p5-recording-scene-product-first/version2.json",
        "4e5b0e72817f08342b52299278e2f68dc47b3be901c4e1197587e761c445498c"),
    "tool_execution": ("f2ba964ebfcd138aea05eca260c84640b3476dc0",
        "p0-recording-agent-owned-production/postgres-execution.json",
        "109e776b5f594c3905ae14b86561e48a81002de2cda497d6326635fc53fa82f8"),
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
