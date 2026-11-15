from __future__ import annotations

import hashlib
import pytest


def _reference(path, artifact_id="artifact"):
    from src.runtime.framework_database_backup_inventory import FrameworkLocalFileReference

    content = path.read_bytes()
    return FrameworkLocalFileReference(artifact_id=artifact_id, path=str(path), status="present",
        sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))


@pytest.mark.asyncio
async def test_local_file_backup_round_trip_and_conflict_is_non_destructive(tmp_path):
    from src.runtime.framework_local_file_backup import backup_local_files, restore_local_files

    source = tmp_path / "report.json"
    source.write_bytes(b"local evidence")
    archive = tmp_path / "local.zip"
    reference = await backup_local_files((_reference(source),), archive)
    target = tmp_path / "restored"
    target.mkdir()
    assert await restore_local_files(archive, reference, target) == {"created": 1, "existing": 0}
    restored = target / "artifact" / "report.json"
    assert restored.read_bytes() == source.read_bytes()
    assert await restore_local_files(archive, reference, target) == {"created": 0, "existing": 1}
    restored.write_bytes(b"different")
    with pytest.raises(ValueError, match="differs"):
        await restore_local_files(archive, reference, target)
    assert restored.read_bytes() == b"different"


@pytest.mark.asyncio
async def test_local_file_backup_rejects_stale_observation_without_publishing(tmp_path):
    from src.runtime.framework_local_file_backup import backup_local_files

    source = tmp_path / "report.json"
    source.write_bytes(b"original")
    reference = _reference(source)
    source.write_bytes(b"changed")
    archive = tmp_path / "local.zip"
    with pytest.raises(ValueError, match="differs"):
        await backup_local_files((reference,), archive)
    assert not archive.exists()
    assert not list(tmp_path.glob(".framework-local-*"))
