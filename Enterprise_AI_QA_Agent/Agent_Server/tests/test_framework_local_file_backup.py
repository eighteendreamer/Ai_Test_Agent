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
async def test_local_file_backup_restores_to_explicit_cross_host_destination(tmp_path):
    from src.runtime.framework_local_file_backup import backup_local_files, restore_local_files

    source_root = tmp_path / "source-host"
    target_root = tmp_path / "target-host"
    source = source_root / "artifacts" / "report.json"
    target = target_root / "mapped" / source.name
    source.parent.mkdir(parents=True)
    target_root.mkdir()
    source.write_bytes(b"cross-host local evidence")
    reference = _reference(source, "cross-host-artifact")
    archive = tmp_path / "local-cross-host.zip"
    backup = await backup_local_files((reference,), archive)
    source.unlink()
    assert await restore_local_files(archive, backup, target_root, originals=(reference,),
        artifact_destinations={reference.artifact_id: target}) == {"created": 1, "existing": 0}
    assert target.read_bytes() == b"cross-host local evidence"


@pytest.mark.asyncio
async def test_local_file_backup_rejects_mapped_destination_escape_before_writes(tmp_path):
    from src.runtime.framework_local_file_backup import backup_local_files, restore_local_files

    source = tmp_path / "source" / "report.json"
    source.parent.mkdir()
    source.write_bytes(b"escape check")
    reference = _reference(source, "escape-artifact")
    archive = tmp_path / "local.zip"
    backup = await backup_local_files((reference,), archive)
    source.unlink()
    target_root = tmp_path / "target"
    target_root.mkdir()
    outside = tmp_path / "outside" / source.name
    with pytest.raises(ValueError, match="escapes destination root"):
        await restore_local_files(archive, backup, target_root, originals=(reference,),
            artifact_destinations={reference.artifact_id: outside})
    assert not list(target_root.rglob("*"))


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


@pytest.mark.asyncio
async def test_local_file_backup_rejects_duplicate_artifact_identity_before_publishing(tmp_path):
    from src.runtime.framework_local_file_backup import backup_local_files

    paths = [tmp_path / name for name in ('first.bin', 'second.bin')]
    for path in paths:
        path.write_bytes(path.name.encode())
    archive = tmp_path / 'files.zip'
    with pytest.raises(ValueError, match='unique'):
        await backup_local_files(tuple(_reference(path) for path in paths), archive)
    assert not archive.exists() and not list(tmp_path.glob('.framework-local-*'))


@pytest.mark.asyncio
@pytest.mark.parametrize('invalid', [
    'outside_root', 'occupied', 'duplicate_identity', 'filename_drift', 'blocked_parent', 'planned_parent',
])
async def test_original_file_restore_preflights_all_frozen_paths_before_writes(tmp_path, invalid):
    from src.runtime.framework_local_file_backup import backup_local_files, restore_local_files

    source_root = tmp_path / 'artifacts'
    source_root.mkdir()
    paths = [source_root / name for name in ('first.bin', 'second.bin')]
    for path in paths:
        path.write_bytes(path.name.encode())
    originals = tuple(_reference(path, f'artifact-{index}') for index, path in enumerate(paths))
    archive = tmp_path / 'files.zip'
    reference = await backup_local_files(originals, archive)
    for path in paths:
        path.unlink()
    root = source_root
    if invalid == 'outside_root':
        root = tmp_path / 'different-root'
        root.mkdir()
    elif invalid == 'occupied':
        paths[1].write_bytes(b'conflicting')
    elif invalid == 'duplicate_identity':
        originals = (*originals, originals[0])
    elif invalid == 'blocked_parent':
        parent = source_root / 'blocked'
        parent.write_bytes(b'existing-file')
        originals = (originals[0], originals[1].model_copy(update={'path': str(parent / paths[1].name)}))
    elif invalid == 'planned_parent':
        originals = (originals[0], originals[1].model_copy(update={'path': str(paths[0] / paths[1].name)}))
    else:
        originals = (originals[0], originals[1].model_copy(update={'path': str(source_root / 'renamed.bin')}))
    with pytest.raises(ValueError):
        await restore_local_files(archive, reference, root, originals=originals)
    assert not paths[0].exists()
    assert paths[1].read_bytes() == b'conflicting' if invalid == 'occupied' else not paths[1].exists()
    if invalid == 'blocked_parent':
        assert parent.read_bytes() == b'existing-file'


@pytest.mark.asyncio
@pytest.mark.parametrize('conflict', [True, False])
async def test_original_file_restore_rejects_competing_frozen_paths_before_writes(tmp_path, conflict):
    from src.runtime.framework_local_file_backup import backup_local_files, restore_local_files

    paths = [tmp_path / folder / 'report.bin' for folder in ('first', 'second')]
    for index, path in enumerate(paths):
        path.parent.mkdir()
        path.write_bytes(str(index if conflict else 0).encode())
    originals = tuple(_reference(path, f'artifact-{index}') for index, path in enumerate(paths))
    archive = tmp_path / 'files.zip'
    reference = await backup_local_files(originals, archive)
    for path in paths:
        path.unlink()
    competing = (originals[0], originals[1].model_copy(update={'path': originals[0].path}))
    if conflict:
        with pytest.raises(ValueError):
            await restore_local_files(archive, reference, tmp_path, originals=competing)
        assert not any(path.exists() for path in paths)
    else:
        assert await restore_local_files(archive, reference, tmp_path, originals=competing) == {'created': 1, 'existing': 1}
        assert paths[0].read_bytes() == b'0' and not paths[1].exists()
