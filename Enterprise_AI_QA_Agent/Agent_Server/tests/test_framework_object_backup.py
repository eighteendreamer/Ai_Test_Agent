"""Private object archives restore declared bytes at their original URI."""
from __future__ import annotations

import asyncio
import hashlib
from io import BytesIO
import json
import logging
import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import uuid4
import zipfile

from botocore.exceptions import ClientError
import pytest

from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.schemas.framework_model_call import FrameworkModelObject


class Objects:
    def __init__(self):
        self.values = {}
        self.puts = []
        self.gets = []

    def get_object(self, *, Bucket, Key):
        self.gets.append((Bucket, Key))
        if (Bucket, Key) not in self.values:
            raise ClientError({'Error': {'Code': 'NoSuchKey'}, 'ResponseMetadata': {'HTTPStatusCode': 404}}, 'GetObject')
        raw, kind = self.values[Bucket, Key]
        return {'Body': BytesIO(raw), 'ContentType': kind, 'ContentLength': len(raw)}

    def put_object(self, **values):
        self.puts.append(values)
        assert values['IfNoneMatch'] == '*'
        key = values['Bucket'], values['Key']
        if key in self.values:
            raise ClientError({'Error': {'Code': 'PreconditionFailed'}, 'ResponseMetadata': {'HTTPStatusCode': 412}}, 'PutObject')
        self.values[key] = values['Body'], values['ContentType']


@pytest.fixture
def storage(tmp_path):
    client = Objects()
    service = ArtifactStorageService(SimpleNamespace(storage=SimpleNamespace(
        artifact_root_dir=str(tmp_path), artifact_storage_backend='rustfs')))
    service._rustfs_client = lambda: client
    return service, client


def original(client, key, content):
    client.values['owned-test', key] = content, 'application/json'
    return FrameworkModelObject(storage_uri='rustfs://owned-test/' + key,
        sha256=hashlib.sha256(content).hexdigest(), size_bytes=len(content))


@pytest.mark.asyncio
async def test_archive_restores_original_uris_and_deduplicated_bytes_without_overwrite(storage, tmp_path):
    from src.runtime.framework_object_backup import backup_framework_objects, restore_framework_objects

    service, client = storage
    a = original(client, 'root/request.json', b'{"request":1}')
    b = original(client, 'branch/request.json', b'{"request":1}')
    path = tmp_path / 'private-objects.zip'
    reference = await backup_framework_objects(service, [a, b, a], path)
    with zipfile.ZipFile(path) as archive:
        assert set(archive.namelist()) == {'manifest.json', 'objects/' + a.sha256}
    client.values.clear()
    assert await restore_framework_objects(service, path, reference) == {'created': 2, 'existing': 0}
    assert client.values == {('owned-test', 'root/request.json'): (b'{"request":1}', 'application/json'),
        ('owned-test', 'branch/request.json'): (b'{"request":1}', 'application/json')}
    before = dict(client.values)
    assert await restore_framework_objects(service, path, reference) == {'created': 0, 'existing': 2}
    assert client.values == before
    assert all(call['IfNoneMatch'] == '*' for call in client.puts)


@pytest.mark.asyncio
async def test_changed_source_never_publishes_archive(storage, tmp_path):
    from src.runtime.framework_object_backup import backup_framework_objects

    service, client = storage
    value = original(client, 'response.json', b'original')
    client.values['owned-test', 'response.json'] = b'changed', 'application/json'
    path = tmp_path / 'failed.zip'
    with pytest.raises(ValueError, match='differs'):
        await backup_framework_objects(service, [value], path)
    assert not path.exists()
    assert not list(tmp_path.glob('.framework-objects-*'))
    assert not client.puts


@pytest.mark.asyncio
async def test_corrupt_archive_never_writes_and_existing_conflict_is_preserved(storage, tmp_path):
    from src.runtime.framework_object_backup import backup_framework_objects, restore_framework_objects

    service, client = storage
    value = original(client, 'result.json', b'original')
    path = tmp_path / 'objects.zip'
    reference = await backup_framework_objects(service, [value], path)
    raw = path.read_bytes()
    path.write_bytes(raw + b'corruption')
    client.values.clear()
    with pytest.raises(ValueError, match='differs'):
        await restore_framework_objects(service, path, reference)
    assert not client.puts
    path.write_bytes(raw)
    client.values['owned-test', 'result.json'] = b'conflict', 'application/json'
    with pytest.raises(ValueError, match='differs'):
        await restore_framework_objects(service, path, reference)
    assert client.values['owned-test', 'result.json'][0] == b'conflict'


@pytest.mark.asyncio
async def test_archive_destination_and_reference_conflicts_are_not_replaced(storage, tmp_path):
    from src.runtime.framework_object_backup import backup_framework_objects

    service, client = storage
    value = original(client, 'response.json', b'original')
    path = tmp_path / 'archive.zip'
    path.write_bytes(b'previous')
    with pytest.raises(FileExistsError):
        await backup_framework_objects(service, [value], path)
    assert path.read_bytes() == b'previous'
    other = value.model_copy(update={'sha256': '0' * 64})
    with pytest.raises(ValueError, match='Conflicting'):
        await backup_framework_objects(service, [value, other], tmp_path / 'new.zip')
    assert not client.gets


@pytest.mark.asyncio
async def test_restore_denied_write_does_not_fallback_or_hide_the_error(storage, tmp_path, monkeypatch):
    from src.runtime.framework_object_backup import backup_framework_objects, restore_framework_objects

    service, client = storage
    value = original(client, 'result.json', b'original')
    path = tmp_path / 'objects.zip'
    reference = await backup_framework_objects(service, [value], path)
    client.values.clear()
    attempts = []

    def denied(**values):
        attempts.append(values)
        raise ClientError({'Error': {'Code': 'AccessDenied'},
            'ResponseMetadata': {'HTTPStatusCode': 403}}, 'PutObject')

    monkeypatch.setattr(client, 'put_object', denied)
    with pytest.raises(ClientError, match='AccessDenied'):
        await restore_framework_objects(service, path, reference)
    assert len(attempts) == 1 and attempts[0]['IfNoneMatch'] == '*'
    assert client.values == {}


@pytest.mark.asyncio
async def test_valid_outer_digest_cannot_hide_corrupt_object_member(storage, tmp_path):
    from src.runtime.framework_object_backup import backup_framework_objects, restore_framework_objects, ObjectBackupReference

    service, client = storage
    value = original(client, 'result.json', b'original')
    path = tmp_path / 'objects.zip'
    await backup_framework_objects(service, [value], path)
    with zipfile.ZipFile(path) as archive:
        manifest = archive.read('manifest.json')
    with zipfile.ZipFile(path, 'w') as archive:
        archive.writestr('manifest.json', manifest)
        archive.writestr('objects/' + value.sha256, b'corrupt')
    raw = path.read_bytes()
    reference = ObjectBackupReference(archive_sha256=hashlib.sha256(raw).hexdigest(),
        size_bytes=len(raw), object_count=1)
    client.values.clear()
    with pytest.raises(ValueError, match='differs'):
        await restore_framework_objects(service, path, reference)
    assert not client.puts


def test_restore_archive_diagnostics_are_rendered_without_private_content():
    from src.core.log_format import ContextFormatter

    record = logging.LogRecord('object-backup', logging.ERROR, '', 1, 'framework_object_restore_failed', (), None)
    record.__dict__.update(archive_sha256='a' * 64, object_count=2, created_count=1,
        existing_count=0, status_code=403, private_content='PRIVATE_OBJECT_BODY')
    output = ContextFormatter('%(message)s').format(record)
    assert '"archive_sha256":"' + 'a' * 64 + '"' in output
    assert '"object_count":2' in output and '"created_count":1' in output
    assert '"status_code":403' in output
    assert 'PRIVATE_OBJECT_BODY' not in output


def test_operator_cli_exposes_explicit_dump_and_restore_arguments(tmp_path):
    observed = subprocess.run([sys.executable, '-m', 'src.cli.framework_object_backup', 'dump', '--help'],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    (tmp_path / 'cli-help.stdout').write_bytes(observed.stdout)
    (tmp_path / 'cli-help.stderr').write_bytes(observed.stderr)
    assert observed.returncode == 0, (observed.stdout, observed.stderr)
    assert all(name in observed.stdout for name in (b'--objects', b'--archive', b'--reference'))


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_LIVE_RUSTFS_TESTS') != '1', reason='requires the existing authorized RustFS service')
async def test_real_rustfs_restores_only_owned_missing_objects_and_keeps_conflicting_bytes(tmp_path):
    from src.core.config import get_settings
    from src.runtime.framework_object_backup import backup_framework_objects, restore_framework_objects

    settings = get_settings().model_copy(deep=True)
    settings.storage.rustfs_endpoint = os.getenv('QA_LIVE_RUSTFS_ENDPOINT', settings.storage.rustfs_endpoint)
    bucket = 'h12-' + uuid4().hex[:24]
    settings.storage.rustfs_bucket = bucket
    service = ArtifactStorageService(settings)
    values = []
    try:
        for key, raw in [('model/request.json', b'{"original_request":1}'),
            ('result/wire.bin', b'\x00original-response\xff')]:
            value = FrameworkModelObject(storage_uri='rustfs://' + bucket + '/' + key,
                sha256=hashlib.sha256(raw).hexdigest(), size_bytes=len(raw))
            values.append(value)
            await service.store_uploaded_bytes(content=raw, filename='unused', object_prefix='',
                object_name=key, content_type='application/octet-stream')
        path = tmp_path / 'real-private-objects.zip'
        reference = await backup_framework_objects(service, values, path)
        source = tmp_path / 'declared-objects.json'
        source.write_text(json.dumps([value.model_dump(mode='json') for value in values]), encoding='utf-8')
        cli_archive, cli_reference = tmp_path / 'cli-objects.zip', tmp_path / 'cli-reference.json'
        env = {key: value for key, value in os.environ.items() if key.upper().split('__')[0] != 'STORAGE'}
        env['STORAGE'] = settings.storage.model_dump_json()

        async def cli(operation):
            args = [sys.executable, '-m', 'src.cli.framework_object_backup', operation,
                '--archive', str(cli_archive), '--reference', str(cli_reference)]
            if operation == 'dump':
                args += ['--objects', str(source)]
            observed = await asyncio.to_thread(subprocess.run, args, env=env,
                cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=45)
            (tmp_path / ('cli-' + operation + '.stdout')).write_bytes(observed.stdout)
            (tmp_path / ('cli-' + operation + '.stderr')).write_bytes(observed.stderr)
            assert observed.returncode == 0, (observed.stdout, observed.stderr)
            return json.loads(observed.stdout)

        assert (await cli('dump'))['object_count'] == 2
        for value in values:
            await service.delete_object_uri(value.storage_uri)
            with pytest.raises(RuntimeError):
                await service.read_object_uri(value.storage_uri)
        assert await cli('restore') == {'created': 2, 'existing': 0}
        assert await restore_framework_objects(service, path, reference) == {'created': 0, 'existing': 2}
        client = service._rustfs_client()
        # A real conditional write must reject a concurrent different object.
        client.put_object(Bucket=bucket, Key='model/request.json', Body=b'owned-conflict',
            ContentType='application/octet-stream')
        with pytest.raises(ValueError, match='differs'):
            await restore_framework_objects(service, path, reference)
        assert (await service.read_object_uri(values[0].storage_uri))['content'] == b'owned-conflict'
    finally:
        for value in values:
            await service.delete_object_uri(value.storage_uri)
        await service.close()
