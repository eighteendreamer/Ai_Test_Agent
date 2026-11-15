"""File restore success must survive the production INFO logger level."""
from __future__ import annotations

import hashlib
import logging

import pytest


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["runner", "local"])
async def test_file_restore_success_uses_nonreserved_log_fields(tmp_path, caplog, kind):
    from src.runtime import framework_local_file_backup, framework_runner_backup
    from src.runtime.framework_database_backup_inventory import FrameworkLocalFileReference
    from src.core.log_format import ContextFormatter

    source = tmp_path / "evidence.json"
    source.write_bytes(b'{"test_evidence":true}')
    archive = tmp_path / "files.zip"
    if kind == "runner":
        module = framework_runner_backup
        reference = await module.backup_runner_files((("server_state", source),), archive)
        restore = module.restore_runner_files
        event = "framework_runner_backup_restored"
    else:
        module = framework_local_file_backup
        item = FrameworkLocalFileReference(artifact_id="artifact", path=str(source), status="present",
            sha256=hashlib.sha256(source.read_bytes()).hexdigest(), size_bytes=source.stat().st_size)
        reference = await module.backup_local_files((item,), archive)
        restore = module.restore_local_files
        event = "framework_local_file_backup_restored"
    destination = tmp_path / "restored"
    destination.mkdir()
    with caplog.at_level(logging.INFO, logger=module.__name__):
        assert await restore(archive, reference, destination) == {"created": 1, "existing": 0}
        assert await restore(archive, reference, destination) == {"created": 0, "existing": 1}
    records = [record for record in caplog.records if record.message == event]
    assert [(record.created_count, record.existing_count) for record in records] == [(1, 0), (0, 1)]
    for record in records:
        assert type(record.created) is float
        rendered = ContextFormatter("%(message)s").format(record)
        assert '"created_count":' in rendered and '"existing_count":' in rendered
        assert str(source) not in rendered and "test_evidence" not in rendered
