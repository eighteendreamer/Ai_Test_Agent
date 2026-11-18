"""Other native protocols consume the same strict manifest recovery chain."""
import json

import pytest

from tests.test_framework_chat_models import TRANSPORTS
from tests.test_framework_installed_approval import pytestmark
from tests.test_framework_installed_lifecycle import installed_releases
from tests.test_framework_installed_manifest import (
    test_independent_manifest_restore_continues_original_pending_approval as run_manifest,
)
from tests.test_framework_mysql_backup import mysql_tools
from tests.test_framework_postgres_backup import postgres_commands


@pytest.mark.asyncio
@pytest.mark.parametrize("transport", [value for value in TRANSPORTS if value != "openai_chat_completions"])
@pytest.mark.parametrize("decision", ["approved", "denied"])
async def test_other_native_protocol_restores_strict_manifest_and_original_approval(
        tmp_path, installed_releases, postgres_commands, mysql_tools, decision, transport):
    await run_manifest(tmp_path, installed_releases, postgres_commands, mysql_tools,
        decision, "retention", transport=transport)
    main = json.loads((tmp_path / "sdk-main-result.json").read_text(encoding="utf-8"))
    assert main["transport"] == transport
    provider = json.loads((tmp_path / "sdk-main-provider.json").read_text(encoding="utf-8"))
    assert len(provider["requests"]) == main["provider_requests"] == (6 if decision == "approved" else 3)
    paths = {request["path"].partition("?")[0] for request in provider["requests"]}
    if transport == "google_gemini_generate_content":
        assert paths and all(path.startswith("/v1beta/models/") and path.rsplit(":", 1)[-1] in {
            "generateContent", "streamGenerateContent"} for path in paths)
    else:
        assert paths == {{"openai_responses": "/v1/responses", "anthropic_messages": "/v1/messages"}[transport]}
    result = json.loads((tmp_path / "installed-manifest-result.json").read_text(encoding="utf-8"))
    assert result["transport"] == transport and result["recovery_gate"] == "retention"
    (tmp_path / "installed-manifest-protocol-result.json").write_text(json.dumps({
        "decision": decision, "transport": transport, "paths": sorted(paths),
        "reference": result["reference"], "manifest_id": result["manifest_id"],
        "scope": "independent release and strict four-store restore; controlled native SDK HTTP"},
        indent=2), encoding="utf-8")
