"""Exact committed release really executes approved/denied SDK formal chains.

Child Python uses restored production src and external existing acceptance
fixtures. This is not full main/CLI, a new dependency install or live supplier.
"""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

from tests.test_ai_stream_main_composition_live import committed_sdk_release
from tests.test_framework_chat_models import TRANSPORTS
from tests.ai_stream_archived_execution_ports import source_inventory
from tests.test_execution_worker_cli import child_environment
from src.core.config import get_settings
from src.runtime.framework_release_archive import verify_release


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_ARCHIVED_AI_EXECUTION") != "1",
    reason="explicit independent archived SDK execution with isolated PG/MySQL/Redis/RustFS")
WORKSPACE = Path(__file__).resolve().parents[1]


def test_archive_source_oracle_rejects_actual_checkout_imports(committed_sdk_release):
    store, source, reference = committed_sdk_release
    # The parent really imports workspace src; it cannot claim to be an
    # archived executor merely because it can verify that archive's hash.
    with pytest.raises(AssertionError, match="outside restored release"):
        source_inventory(source, verify_release(store, reference).model_dump(mode="json"))


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_archived_runner_executes_original_approval_and_only_indexes_its_own_measurement(
        committed_sdk_release, tmp_path, transport, decision):
    store, source, reference = committed_sdk_release
    reference_path = tmp_path / "release-reference.json"
    reference_path.write_text(reference.model_dump_json(), encoding="utf-8")
    # Releases intentionally exclude .env. Reuse the existing independent-CLI
    # settings transport; never copy credentials into the source archive.
    environment = {**child_environment(get_settings()), "QA_ARCHIVED_SOURCE": str(source), "QA_ARCHIVED_STORE": str(store),
        "QA_ARCHIVED_REFERENCE": str(reference_path), "QA_ARCHIVED_EVIDENCE": str(tmp_path),
        "QA_ARCHIVED_TRANSPORT": transport, "QA_ARCHIVED_DECISION": decision}
    command = [sys.executable, "-I", "-B", str(Path(__file__).with_name("ai_stream_archived_execution_ports.py")),
        str(source), str(WORKSPACE), str(tmp_path)]
    with (tmp_path / "archived-execution.stdout").open("wb") as out, (tmp_path / "archived-execution.stderr").open("wb") as err:
        result = await asyncio.to_thread(subprocess.run, command, cwd=tmp_path, env=environment,
            stdin=subprocess.DEVNULL, stdout=out, stderr=err, timeout=360)
    assert result.returncode == 0, "Archived execution failed; inspect preserved child stdout/stderr"
    suite = ET.parse(tmp_path / "child.xml").getroot()[0]
    assert (int(suite.get("tests")), int(suite.get("failures")), int(suite.get("errors")), int(suite.get("skipped"))) == (1, 0, 0, 0)
    inventory = json.loads((tmp_path / "archived-source-inventory.json").read_text(encoding="utf-8"))
    assert inventory["source_revision"] == reference.source_revision
    assert inventory["all_src_inside_release"] and inventory["original_exitstatus"] == 0
    assert len(inventory["src_modules"]) > 1
    factory = json.loads((tmp_path / "archived-factory.json").read_text(encoding="utf-8"))
    assert factory["binding_release"] == reference.model_dump(mode="json")
    assert factory["same_original_ports"] and factory["factory_configured"]
    outcome = json.loads((tmp_path / "formal-load-outcome.json").read_text(encoding="utf-8"))
    assert outcome["decision"] == decision
    assert outcome["status"] == ("passed" if decision == "approved" else "blocked")
    assert outcome["http_requests"] == (5 if decision == "approved" else 2)
    assert outcome["load_requests"] == (3 if decision == "approved" else 0)
    assert outcome["actual_tokens"] == outcome["http_requests"] * 10
    assert [m["type"] for m in outcome["native_messages"]] == ["human", "ai", "tool", "ai"]
    if decision == "approved":
        measured = (tmp_path / "formal-load-original.json").read_bytes()
        history = json.loads((tmp_path / "archived-history-index.json").read_text(encoding="utf-8"))
        assert history["measurement_sha256"] == hashlib.sha256(measured).hexdigest()
        assert len(history["history"]) == 1 and len(history["receipts"]) == 2
        assert history["original_metrics_persistence"]["status"] == "not_configured"
        assert history["execution_disabled_while_indexing"] and history["provider_calls"] == 5
    else:
        assert not (tmp_path / "formal-load-original.json").exists()
        assert not (tmp_path / "archived-history-index.json").exists()
