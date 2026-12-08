"""The installed current release keeps pending approvals through API rollback."""
from contextlib import asynccontextmanager
import json
import os

import pytest

from src.runtime.framework_release_archive import FrameworkReleaseReference
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_main,
)
from tests.test_execution_worker_cli import child_environment, isolated_runtime, wait_api
from tests.test_framework_installed_approval import (
    ReleaseProcesses, build_installed_release_pair, database_originals, pytestmark,
)
from tests.test_framework_installed_lifecycle import installed_releases
from tests.test_framework_chat_models import TRANSPORTS
from tests.test_rustfs_installed_sdk import scoped_installed_releases


@pytest.fixture(scope="module")
def rollback_releases(request):
    if os.getenv("RUN_OFFLINE_RELEASE_INSTALL") == "1":
        return request.getfixturevalue("scoped_installed_releases")
    return request.getfixturevalue("installed_releases")


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", TRANSPORTS)
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_current_installed_release_accepts_original_approval_after_api_rollback(
        tmp_path, rollback_releases, decision, transport):
    evidence, material, pythons, prefixes = rollback_releases
    store, references, sources = await build_installed_release_pair(tmp_path, rollback_releases)
    reference, source = references[1], sources[1]
    observed = []

    def process_factory(directory, settings):
        return ReleaseProcesses(directory, settings, python=pythons[1],
            source=source, store=store, reference=reference)

    @asynccontextmanager
    async def runtime(directory):
        async with isolated_runtime(directory, processes_factory=process_factory) as ports:
            yield ports

    async def waiting_probe(client, settings, processes, waiting):
        # Restart only the API owned by this test, while the original graph is
        # parked and before the human decision is submitted through HTTP.
        run_id = waiting["run_id"]
        response = await client.get("/runs/" + run_id)
        assert response.status_code == 200
        original_detail = response.json()
        original_rows = database_originals(settings)
        (tmp_path / "api-rollback-before.json").write_text(json.dumps(original_rows, indent=2), encoding="utf-8")
        original_api, = [child for child, out, _ in processes.children
            if out.name.endswith("sdk-main-api.stdout")]
        await processes.stop(original_api)
        settings.deep_agents.new_turns_enabled = False
        settings.deep_agents.message_submission_policy = None
        settings.deep_agents.controlled_case_submission_policy = None
        processes.env = child_environment(settings)
        api = processes.start("sdk-main-api-rollback", "-m", "uvicorn", "src.main:app",
            "--host", "127.0.0.1", "--port", str(client.base_url.port))
        await wait_api(client, api)
        restored = await client.get("/runs/" + run_id)
        (tmp_path / "api-rollback-http-after.json").write_text(restored.text, encoding="utf-8")
        assert restored.status_code == 200 and restored.json() == original_detail
        restored_rows = database_originals(settings)
        (tmp_path / "api-rollback-after.json").write_text(json.dumps(restored_rows, indent=2), encoding="utf-8")
        assert restored_rows == original_rows, "API rollback changed the parked original graph or business rows"
        observed.append({"decision": decision, "transport": transport, "unchanged_tables": len(original_rows),
            "waiting_approval_id": waiting["approval_id"], "same_http_port": client.base_url.port})

    await run_main(tmp_path, (store, source, FrameworkReleaseReference.model_validate(reference)),
        decision, transport, runtime_factory=runtime, approval_wait_probe=waiting_probe)
    assert len(observed) == 1
    proofs = {path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in tmp_path.glob("*.release.json")}
    assert set(proofs) == {name + ".release.json" for name in (
        "sdk-main-api", "sdk-main-api-rollback", "sdk-run-admission", "sdk-v2-0", "sdk-v2-1",
        "sdk-run-terminal-ack", "sdk-v2-terminal-duplicate")}
    initial = {"sdk-main-api.release.json", "sdk-run-admission.release.json", "sdk-v2-0.release.json"}
    for name, proof in proofs.items():
        assert proof["release_reference"] == reference
        assert proof["prefix"] == str(prefixes[1]) and proof["source_root"] == str(source)
        assert proof["dependency_count"] == len(material["observations"][1]["dependencies"])
        assert proof["src_module_count"] > 100
        assert proof["phase"] == ("imports_checked" if proof["module"] == "uvicorn" else "returned")
        assert proof["new_turns_enabled"] is (name in initial)
        assert proof["case_policy_configured"] is (name in initial)
        assert proof["message_policy_configured"] is False
        stderr = (tmp_path / name.replace(".release.json", ".stderr")).read_text(encoding="utf-8")
        assert "framework_release_preflight_verified" in stderr
        assert reference["source_revision"] in stderr and reference["archive_sha256"] in stderr
    result = json.loads((tmp_path / "sdk-main-result.json").read_text(encoding="utf-8"))
    assert result["transport"] == transport
    assert result["binding"]["release_reference"] == reference
    assert result["job"]["status"] == ("completed" if decision == "approved" else "denied")
    assert result["provider_requests"] == (6 if decision == "approved" else 3)
    provider = json.loads((tmp_path / "sdk-main-provider.json").read_text(encoding="utf-8"))
    assert len(provider["requests"]) == result["provider_requests"]
    paths = {request["path"].partition("?")[0] for request in provider["requests"]}
    if transport == "google_gemini_generate_content":
        assert paths and all(path.startswith("/v1beta/models/") and path.rsplit(":", 1)[-1] in {
            "generateContent", "streamGenerateContent"} for path in paths)
    else:
        assert paths == {{"openai_chat_completions": "/v1/chat/completions",
            "openai_responses": "/v1/responses", "anthropic_messages": "/v1/messages"}[transport]}
    (tmp_path / "installed-current-approval-result.json").write_text(json.dumps({
        "installation_evidence": str(evidence), "reference": reference, "decision": decision, "transport": transport,
        "native_http_paths": sorted(paths),
        "processes": proofs, "rollback": observed,
        "scope": "independent current release main/CLI and same-port API rollback; controlled loopback SDK"},
        indent=2), encoding="utf-8")
