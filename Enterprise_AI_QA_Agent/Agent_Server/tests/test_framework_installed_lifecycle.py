"""Bounded online checks of explicit, previously installed independent releases."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess

import pytest
from redis.asyncio import Redis

from src.core.config import DeepAgentsConfig
from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_execution_worker_cli import child_environment, configure_live_rustfs, isolated_runtime
from tests.test_framework_independent_install import ROOT, run_logged
from tests.test_framework_independent_lifecycle import PORTS, PROBE


pytestmark = pytest.mark.skipif(any(os.getenv(name) != '1' for name in (
    'RUN_INSTALLED_RELEASE_LIFECYCLE', 'RUN_LIVE_EXECUTION_CLI_TESTS')),
    reason='requires explicit installation evidence, two independent Python prefixes and authorized services')


def committed_lock_bytes() -> bytes:
    return subprocess.check_output(
        ['git', 'cat-file', 'blob', 'HEAD:Enterprise_AI_QA_Agent/requirements.lock'],
        cwd=ROOT, timeout=30,
    )


@pytest.fixture(scope='module')
def installed_releases():
    evidence = Path(os.environ['QA_RELEASE_INSTALL_EVIDENCE']).resolve(strict=True)
    material = json.loads((evidence / 'independent-install-result.json').read_text(encoding='utf-8'))
    committed_lock = committed_lock_bytes()
    assert material['requirements_sha256'] == hashlib.sha256(committed_lock).hexdigest()
    assert len(material['references']) == len(material['observations']) == 2
    assert material['references'][0]['archive_sha256'] != material['references'][1]['archive_sha256']
    pythons = [Path(os.environ['QA_RELEASE_' + name + '_PYTHON']).resolve(strict=True)
        for name in ('PRODUCER', 'CONSUMER')]
    prefixes = [python.parent.parent for python in pythons]
    assert prefixes[0] != prefixes[1]
    for name, prefix in zip(('producer', 'consumer'), prefixes):
        assert 'include-system-site-packages = false' in (prefix / 'pyvenv.cfg').read_text(encoding='utf-8')
        assert (evidence / (name + '-check.stdout')).read_text(encoding='utf-8').strip() == 'No broken requirements found.'
    return evidence, material, pythons, prefixes


@pytest.mark.asyncio
@pytest.mark.parametrize('number', [0, 1], ids=['producer', 'consumer'])
@pytest.mark.parametrize('mode', ['lifespan', 'cli_configuration', 'cli_release'])
async def test_evidenced_independent_release_runs_original_online_entry(
        tmp_path, installed_releases, number, mode):
    evidence, material, pythons, prefixes = installed_releases
    reference = material['references'][number]
    source, store = evidence / ('installed-' + str(number)), evidence / 'releases'
    assert source.is_dir() and store.is_dir()
    assert (source / 'requirements.lock').read_bytes() == committed_lock_bytes()
    async with isolated_runtime(tmp_path) as (settings, processes, queue, objects, owned):
        configure_live_rustfs(settings)
        stream = settings.orchestration.agent_task_stream + ':installed-v2'
        settings.orchestration.agent_task_v2_stream = stream
        settings.orchestration.agent_task_v2_consumer_group = stream + ':workers'
        reference_path = tmp_path / 'reference.json'
        reference_path.write_text(json.dumps(reference), encoding='utf-8')
        settings.deep_agents = DeepAgentsConfig(**{**settings.deep_agents.model_dump(),
            'enabled': True, 'checkpoint_enabled': True, 'governed_tools_enabled': True,
            'controlled_case_execution_enabled': True, 'new_turns_enabled': False,
            'message_submission_policy': None, 'controlled_case_submission_policy': None,
            'release_store': store, 'release_reference': reference_path,
            'ai_stream_load_enabled': True, 'ai_stream_history_enabled': True})
        generated = child_environment(settings)
        environment = {key: os.environ[key] for key in ('SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP')
            if key in os.environ}
        environment.update({key: value for key, value in generated.items()
            if key.lower() in type(settings).model_fields})
        environment['PYTHONIOENCODING'] = 'utf-8'
        redis = Redis.from_url(settings.database.redis_url)
        try:
            stdout = await asyncio.to_thread(run_logged, tmp_path, 'installed-entry',
                [str(pythons[number]), '-I', '-B', '-c', PROBE, str(PORTS), str(source), mode, str(prefixes[number])],
                cwd=source, environment=environment, timeout=180)
            results = [json.loads(line) for line in stdout.splitlines() if line.startswith('{"probe":')]
            original, = [r for r in results if r['probe'] == 'sdk_restored_main']
            independent, = [r for r in results if r['probe'] == 'independent_lifecycle']
            assert original['release_reference'] == reference and original['mode'] == mode
            assert original['profile'] == 'both' and original['src_module_count'] > 100
            assert original['all_src_imports_inside_restored_release'] and original['shared_original_ports']
            assert not original['new_admission_enabled'] and original['sdk_execution_available'] and original['history_enabled']
            assert independent['python_prefix'] == str(prefixes[number]) and independent['services_closed']
            assert independent['dependency_count'] == len(material['observations'][number]['dependencies'])
            if mode != 'lifespan':
                assert original['real_empty_queue_once']
            assert await redis.xlen(stream) == 0 and await redis.xlen(stream + ':dead_letter') == 0
            with postgres_connect(settings) as connection, connection.cursor() as cursor:
                for table in (settings.database.postgres_tool_job_table, settings.database.postgres_agent_task_table):
                    cursor.execute(f'SELECT count(*) AS total FROM {table}')
                    assert cursor.fetchone()['total'] == 0
            assert owned == []
            (tmp_path / 'installed-lifecycle-result.json').write_text(json.dumps({
                'reference': reference, **original, **independent,
                'requirements_sha256': material['requirements_sha256'],
                'installation_evidence': str(evidence),
                'scope': 'explicit previously installed independent environments; no new install, model or pending approval'},
                indent=2), encoding='utf-8')
        finally:
            keys = {stream, stream + ':dead_letter', *settings.orchestration.redis_task_outbox_streams.split(',')}
            for key in keys:
                assert key.startswith(settings.orchestration.agent_task_stream.rsplit(':', 1)[0] + ':')
                assert await redis.xlen(key) == 0
            await redis.delete(*keys)
            await redis.aclose()
