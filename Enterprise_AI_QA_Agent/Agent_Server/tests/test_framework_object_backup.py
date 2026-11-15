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
@pytest.mark.parametrize('state', ['missing', 'existing', 'bytes', 'content_type'])
async def test_remote_object_preflight_is_read_only_and_compares_existing_content(storage, tmp_path, state):
    from src.runtime import framework_object_backup as backup

    service, client = storage
    value = original(client, 'result.json', b'original')
    path = tmp_path / 'preflight.zip'
    reference = await backup.backup_framework_objects(service, [value], path)
    if state == 'missing':
        client.values.clear()
    elif state == 'bytes':
        client.values['owned-test', 'result.json'] = b'conflict', 'application/json'
    elif state == 'content_type':
        client.values['owned-test', 'result.json'] = b'original', 'text/plain'
    before = dict(client.values)
    if state in {'bytes', 'content_type'}:
        with pytest.raises(ValueError, match='differs'):
            await backup.validate_framework_object_restore_target(service, path, reference)
    else:
        await backup.validate_framework_object_restore_target(service, path, reference)
    assert client.values == before and not client.puts


@pytest.mark.asyncio
@pytest.mark.parametrize('status,code', [(404, 'NoSuchKey'), (404, 'NoSuchBucket'),
    (403, 'AccessDenied'), (500, 'InternalError')])
async def test_optional_object_read_only_classifies_confirmed_missing_key(storage, monkeypatch, status, code):
    service, client = storage
    failure = ClientError({'Error': {'Code': code}, 'ResponseMetadata': {'HTTPStatusCode': status}}, 'GetObject')

    def failed_get(**kwargs):
        raise failure

    monkeypatch.setattr(client, 'get_object', failed_get)
    if (status, code) == (404, 'NoSuchKey'):
        assert await service.read_object_uri_if_exists('rustfs://owned-test/missing.json') is None
    else:
        with pytest.raises(RuntimeError) as caught:
            await service.read_object_uri_if_exists('rustfs://owned-test/missing.json')
        assert caught.value.__cause__ is failure
    assert not client.puts and not client.values


@pytest.mark.asyncio
async def test_object_preflight_does_not_read_remote_targets_for_corrupt_archive(storage, tmp_path):
    from src.runtime import framework_object_backup as backup

    service, client = storage
    value = original(client, 'result.json', b'original')
    path = tmp_path / 'corrupt-preflight.zip'
    reference = await backup.backup_framework_objects(service, [value], path)
    before = dict(client.values)
    client.gets.clear()
    path.write_bytes(path.read_bytes() + b'corrupt')
    with pytest.raises(ValueError, match='differs'):
        await backup.validate_framework_object_restore_target(service, path, reference)
    assert client.values == before and not client.puts and not client.gets


@pytest.mark.asyncio
async def test_preflight_does_not_replace_atomic_restore_check_after_concurrent_write(storage, tmp_path):
    from src.runtime import framework_object_backup as backup

    service, client = storage
    value = original(client, 'result.json', b'original')
    path = tmp_path / 'race.zip'
    reference = await backup.backup_framework_objects(service, [value], path)
    client.values.clear()
    await backup.validate_framework_object_restore_target(service, path, reference)
    client.values['owned-test', 'result.json'] = b'concurrent-owner', 'application/json'
    with pytest.raises(ValueError, match='differs'):
        await backup.restore_framework_objects(service, path, reference)
    assert client.values['owned-test', 'result.json'] == (b'concurrent-owner', 'application/json')
    assert len(client.puts) == 1 and client.puts[0]['IfNoneMatch'] == '*'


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


def test_operator_cli_exposes_tool_artifact_closure_dump(tmp_path):
    observed = subprocess.run([sys.executable, '-m', 'src.cli.framework_object_backup',
        'dump-tool-artifacts', '--help'], cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=30)
    (tmp_path / 'cli-tool-artifacts.stdout').write_bytes(observed.stdout)
    (tmp_path / 'cli-tool-artifacts.stderr').write_bytes(observed.stderr)
    assert observed.returncode == 0, (observed.stdout, observed.stderr)
    assert all(name in observed.stdout for name in (b'--closure', b'--archive', b'--reference'))


def test_operator_cli_exposes_read_only_closure_capture(tmp_path):
    observed = subprocess.run([sys.executable, '-m', 'src.cli.framework_object_backup',
        'capture-tool-artifact-closure', '--help'], cwd=Path(__file__).resolve().parents[1],
        capture_output=True, timeout=30)
    (tmp_path / 'cli-capture-closure.stdout').write_bytes(observed.stdout)
    (tmp_path / 'cli-capture-closure.stderr').write_bytes(observed.stderr)
    assert observed.returncode == 0, (observed.stdout, observed.stderr)
    assert all(name in observed.stdout for name in (b'--source', b'--checkpoint-config', b'--output'))


@pytest.mark.asyncio
async def test_operator_cli_dumps_and_restores_tool_artifact_closure(tmp_path, monkeypatch):
    import src.cli.framework_object_backup as cli

    from src.runtime.framework_consistent_backup import FrameworkBackupArtifactReference, FrameworkBackupClosure

    uri = 'rustfs://configured/session/report.json'
    content = b'{"result":"cli-restore"}'
    artifact = FrameworkBackupArtifactReference(artifact_id='artifact-cli', path=uri,
        storage_mode='path_only', database_content_available=False)
    closure = FrameworkBackupClosure(binding_fingerprint='b' * 64, session_id='session', thread_id='thread',
        checkpoint_schema='backup_test', latest_checkpoint_id='checkpoint', checkpoint_ids=('checkpoint',),
        delta_checkpoint_ids=('checkpoint',), application_identities={'session': ('session',),
            'task': ('task',), 'attempt': ('attempt',), 'tool_artifact': (artifact.artifact_id,)},
        tool_artifact_references=(artifact,))
    closure_path = tmp_path / 'closure.json'
    closure_path.write_text(closure.model_dump_json(), encoding='utf-8')
    archive_path = tmp_path / 'tool-artifacts.zip'
    reference_path = tmp_path / 'tool-artifacts.reference.json'

    class Storage:
        def __init__(self):
            self.objects = {uri: (content, 'application/json')}

        async def read_object_uri(self, object_uri):
            return {'content': self.objects[object_uri][0], 'content_type': self.objects[object_uri][1]}

        async def restore_object_uri_if_absent(self, object_uri, *, content, content_type):
            if object_uri in self.objects:
                return False
            self.objects[object_uri] = (content, content_type)
            return True

        async def close(self):
            pass

    storage = Storage()
    settings = SimpleNamespace(storage=SimpleNamespace(rustfs_bucket='configured'))
    monkeypatch.setattr(cli, 'get_settings', lambda: settings)
    monkeypatch.setattr(cli, 'ArtifactStorageService', lambda _: storage)

    result = await cli.execute(SimpleNamespace(command='dump-tool-artifacts', closure=closure_path,
        archive=archive_path, reference=reference_path))
    assert result['archive_created'] is True and result['object_count'] == 1
    assert archive_path.exists() and reference_path.exists()

    storage.objects.clear()
    restored = await cli.execute(SimpleNamespace(command='restore', archive=archive_path, reference=reference_path))
    assert restored == {'created': 1, 'existing': 0}
    assert storage.objects[uri] == (content, 'application/json')


@pytest.mark.asyncio
@pytest.mark.skipif(os.getenv('RUN_LIVE_RUSTFS_TESTS') != '1', reason='requires the existing authorized RustFS service')
async def test_real_rustfs_tool_artifact_cli_dumps_and_restores_closure(tmp_path):
    from src.application.artifacts.artifact_storage_service import ArtifactStorageService
    from src.core.config import get_settings
    from src.runtime.framework_consistent_backup import FrameworkBackupArtifactReference, FrameworkBackupClosure

    settings = get_settings().model_copy(deep=True)
    settings.storage.rustfs_endpoint = os.getenv('QA_LIVE_RUSTFS_ENDPOINT', settings.storage.rustfs_endpoint)
    service = ArtifactStorageService(settings)
    artifact_key = f'codex-tool-artifact-cli/{uuid4().hex}/report.json'
    uri = f'rustfs://{settings.storage.rustfs_bucket}/{artifact_key}'
    content = b'{"result":"live-cli-restore"}'
    artifact = FrameworkBackupArtifactReference(artifact_id=f'artifact-{uuid4().hex}', path=uri,
        storage_mode='path_only', database_content_available=False)
    closure = FrameworkBackupClosure(binding_fingerprint='b' * 64, session_id='session', thread_id='thread',
        checkpoint_schema='backup_test', latest_checkpoint_id='checkpoint', checkpoint_ids=('checkpoint',),
        delta_checkpoint_ids=('checkpoint',), application_identities={'session': ('session',),
            'task': ('task',), 'attempt': ('attempt',), 'tool_artifact': (artifact.artifact_id,)},
        tool_artifact_references=(artifact,))
    closure_path = tmp_path / 'live-closure.json'
    archive_path = tmp_path / 'live-cli-tool-artifact.zip'
    reference_path = tmp_path / 'live-cli-tool-artifact.reference.json'
    closure_path.write_text(closure.model_dump_json(), encoding='utf-8')
    env = {key: value for key, value in os.environ.items() if key.upper().split('__')[0] != 'STORAGE'}
    env['STORAGE'] = settings.storage.model_dump_json()

    async def cli(*arguments):
        result = await asyncio.to_thread(subprocess.run,
            [sys.executable, '-m', 'src.cli.framework_object_backup', *arguments],
            env=env, cwd=Path(__file__).resolve().parents[1], capture_output=True, timeout=45)
        (tmp_path / ('cli-' + arguments[0] + '.stdout')).write_bytes(result.stdout)
        (tmp_path / ('cli-' + arguments[0] + '.stderr')).write_bytes(result.stderr)
        assert result.returncode == 0, (result.stdout, result.stderr)
        return json.loads(result.stdout)

    try:
        await service.store_uploaded_bytes(content=content, filename='report.json', object_prefix='',
            object_name=artifact_key, bucket_name=settings.storage.rustfs_bucket, content_type='application/json')
        dumped = await cli('dump-tool-artifacts', '--closure', str(closure_path), '--archive', str(archive_path),
            '--reference', str(reference_path))
        assert dumped['archive_created'] is True and dumped['object_count'] == 1
        await service.delete_object_uri(uri)
        assert await cli('restore', '--archive', str(archive_path), '--reference', str(reference_path)) == {
            'created': 1, 'existing': 0,
        }
        assert (await service.read_object_uri(uri))['content'] == content
    finally:
        await service.delete_object_uri(uri)
        await service.close()


@pytest.mark.asyncio
async def test_operator_cli_skips_object_archive_for_database_only_artifacts(tmp_path, monkeypatch):
    import src.cli.framework_object_backup as cli

    from src.runtime.framework_consistent_backup import FrameworkBackupArtifactReference, FrameworkBackupClosure

    artifact = FrameworkBackupArtifactReference(artifact_id='artifact-inline', path='inline://artifact',
        storage_mode='inline_text', database_content_available=True)
    closure = FrameworkBackupClosure(binding_fingerprint='b' * 64, session_id='session', thread_id='thread',
        checkpoint_schema='backup_test', latest_checkpoint_id='checkpoint', checkpoint_ids=('checkpoint',),
        delta_checkpoint_ids=('checkpoint',), application_identities={'session': ('session',),
            'task': ('task',), 'attempt': ('attempt',), 'tool_artifact': (artifact.artifact_id,)},
        tool_artifact_references=(artifact,))
    closure_path = tmp_path / 'closure-inline.json'
    closure_path.write_text(closure.model_dump_json(), encoding='utf-8')
    archive_path = tmp_path / 'no-object-archive.zip'

    class NoRead:
        async def read_object_uri(self, object_uri):
            pytest.fail('Database-only artifact unexpectedly contacted RustFS')

        async def close(self):
            pass

    settings = SimpleNamespace(storage=SimpleNamespace(rustfs_bucket='configured'))
    monkeypatch.setattr(cli, 'get_settings', lambda: settings)
    monkeypatch.setattr(cli, 'ArtifactStorageService', lambda _: NoRead())
    result = await cli.execute(SimpleNamespace(command='dump-tool-artifacts', closure=closure_path,
        archive=archive_path, reference=None))

    assert result == {'archive_created': False, 'object_count': 0}
    assert not archive_path.exists()


@pytest.mark.asyncio
async def test_operator_cli_requires_reference_path_before_reading_external_objects(tmp_path, monkeypatch):
    import src.cli.framework_object_backup as cli

    from src.runtime.framework_consistent_backup import FrameworkBackupArtifactReference, FrameworkBackupClosure

    artifact = FrameworkBackupArtifactReference(artifact_id='artifact-rustfs',
        path='rustfs://configured/session/report.json', storage_mode='path_only', database_content_available=False)
    closure = FrameworkBackupClosure(binding_fingerprint='b' * 64, session_id='session', thread_id='thread',
        checkpoint_schema='backup_test', latest_checkpoint_id='checkpoint', checkpoint_ids=('checkpoint',),
        delta_checkpoint_ids=('checkpoint',), application_identities={'session': ('session',),
            'task': ('task',), 'attempt': ('attempt',), 'tool_artifact': (artifact.artifact_id,)},
        tool_artifact_references=(artifact,))
    closure_path = tmp_path / 'closure-external.json'
    closure_path.write_text(closure.model_dump_json(), encoding='utf-8')
    archive_path = tmp_path / 'orphaned-archive.zip'

    class NoRead:
        async def read_object_uri(self, object_uri):
            pytest.fail('CLI read RustFS before requiring an archive reference path')

        async def close(self):
            pass

    settings = SimpleNamespace(storage=SimpleNamespace(rustfs_bucket='configured'))
    monkeypatch.setattr(cli, 'get_settings', lambda: settings)
    monkeypatch.setattr(cli, 'ArtifactStorageService', lambda _: NoRead())

    with pytest.raises(ValueError, match='--reference'):
        await cli.execute(SimpleNamespace(command='dump-tool-artifacts', closure=closure_path,
            archive=archive_path, reference=None))

    assert not archive_path.exists()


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
