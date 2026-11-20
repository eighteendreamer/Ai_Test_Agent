"""Real restricted source checkpoints restore through the original maintenance path."""
import hashlib
import json

import pytest
from langgraph.checkpoint.base import empty_checkpoint

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.infrastructure.postgres_runtime import postgres_connect
from src.schemas.runtime_binding import RuntimeCheckpointSource
from tests import framework_backup_trial as backup
from tests.test_execution_worker_cli import Processes
from tests.test_framework_checkpoint_fencing import config, start
from tests.test_framework_runtime_database_privileges import (
    restricted_checkpoint_login, checkpoint_harness, harness, backup_databases, postgres_commands,
)


@pytest.mark.asyncio
async def test_original_pg_restore_retains_restricted_source_identity_and_native_checkpoint(
    restricted_checkpoint_login, postgres_commands, tmp_path,
):
    owned = restricted_checkpoint_login
    runtime, maintenance, h = owned.settings, owned.h.settings, owned.h
    await start(h)
    async with owned.provider.open(owner=h.owner.runtime_owner) as writer:
        saved = await writer.aput(config(h), empty_checkpoint(), {}, {})
        await writer.aput_writes(saved, [("result", "restricted-source-original")], "node", "path")
        original = await writer.aget_tuple(saved)
    await owned.provider.close()
    source = RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={"owner_token"}))
    runtime_before = hashlib.sha256(runtime.model_dump_json().encode()).hexdigest()
    selected = getattr(backup, "restore_maintenance_settings")(runtime, maintenance)
    processes = Processes(tmp_path, runtime)
    async with backup.restored_formal_database(selected, processes, tmp_path, commands=postgres_commands) as evidence:
        assert selected.database.postgres_database != runtime.database.postgres_database
        with postgres_connect(runtime) as conn, conn.cursor() as cur:
            cur.execute("SELECT current_user AS name,rolsuper,rolcreatedb,rolcreaterole "
                "FROM pg_roles WHERE rolname=current_user")
            row = cur.fetchone()
            assert row["name"] == owned.role
            assert not any(row[key] for key in ("rolsuper", "rolcreatedb", "rolcreaterole"))
        provider = DeepAgentCheckpointProvider(selected)
        try:
            async with provider.open(source=source) as reader:
                restored = await reader.aget_tuple(saved)
                assert restored.checkpoint == original.checkpoint
                assert restored.metadata == original.metadata and restored.pending_writes == original.pending_writes
        finally:
            await provider.close()
    assert hashlib.sha256(runtime.model_dump_json().encode()).hexdigest() == runtime_before
    assert evidence["original_tables"] == evidence["restored_tables"]
    assert evidence["source_unchanged_after_target_consumption"]
    assert evidence["owned_target_removed_after_no_connections"]
    (tmp_path / "restore-maintenance-identity-evidence.json").write_text(json.dumps({
        "restricted_source_identity_unchanged": True, "source_not_granted_maintenance_rights": True,
        "native_checkpoint_and_pending_writes_equal": True, "original_pg_restore_path": True,
        "owned_target_removed": True, "model_or_tool_calls": 0}, indent=2), encoding="utf-8")
