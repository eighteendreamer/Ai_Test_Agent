"""Real main and CLI lifecycle under two independently installed releases."""
import asyncio
import json
import os
from pathlib import Path
import tempfile

import pytest
from redis.asyncio import Redis

from src.core.config import DeepAgentsConfig
from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_execution_worker_cli import child_environment, configure_live_rustfs, isolated_runtime
from tests.test_framework_independent_install import run_independent_installs, run_logged


pytestmark = pytest.mark.skipif(any(os.getenv(name) != '1' for name in (
    'RUN_OFFLINE_RELEASE_INSTALL', 'RUN_LIVE_EXECUTION_CLI_TESTS')),
    reason='requires hash-locked wheels, fresh environments and authorized isolated runtime services')
PORTS = Path(__file__).with_name('ai_stream_main_composition_ports.py').resolve()
PROBE = r'''
import asyncio, importlib.metadata, json, pathlib, runpy, sys

try:
    ports, source, mode, expected_prefix = sys.argv[1:]
    source, expected_prefix = pathlib.Path(source).resolve(), pathlib.Path(expected_prefix).resolve()
    assert pathlib.Path(sys.prefix).resolve() == expected_prefix
    assert pathlib.Path(sys.base_prefix).resolve() != expected_prefix
    functions = runpy.run_path(ports, run_name='independent_composition_ports')
    asyncio.run(functions['probe'](source, mode, 'both'))
    distributions = list(importlib.metadata.distributions())
    for distribution in distributions:
        assert pathlib.Path(distribution.locate_file('')).resolve().is_relative_to(expected_prefix), distribution.metadata['Name']
    print(json.dumps({'probe': 'independent_lifecycle', 'python_prefix': str(expected_prefix),
        'dependency_count': len(distributions), 'mode': mode, 'services_closed': True}))
except BaseException as exc:
    import traceback
    print('independent_lifecycle_failed ' + json.dumps({'error_type': type(exc).__name__,
        'frames': [{'file': pathlib.Path(f.filename).name, 'line': f.lineno, 'function': f.name}
            for f in traceback.extract_tb(exc.__traceback__)]}), file=sys.stderr)
    raise SystemExit(1) from None
'''


@pytest.mark.asyncio
async def test_two_independent_releases_run_real_main_and_empty_cli_lifecycles(tmp_path):
    # Keep the §520 installs alive for the real service checks. No site-packages
    # copy, source-verifier replacement or AppContainer substitution is involved.
    with tempfile.TemporaryDirectory(prefix='qa-lifecycle-') as environments:
        root = Path(environments)
        await asyncio.to_thread(run_independent_installs, tmp_path, root)
        material = json.loads((tmp_path / 'independent-install-result.json').read_text(encoding='utf-8'))
        references = material['references']
        assert len(references) == 2 and references[0]['archive_sha256'] != references[1]['archive_sha256']
        store = tmp_path / 'releases'
        observations = []
        async with isolated_runtime(tmp_path) as (settings, processes, queue, objects, owned):
            configure_live_rustfs(settings)
            stream = settings.orchestration.agent_task_stream + ':independent-v2'
            settings.orchestration.agent_task_v2_stream = stream
            settings.orchestration.agent_task_v2_consumer_group = stream + ':workers'
            redis = Redis.from_url(settings.database.redis_url)
            try:
                for number, (name, reference) in enumerate(zip(('producer', 'consumer'), references)):
                    prefix = root / name
                    python = prefix / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
                    source = tmp_path / ('installed-' + str(number))
                    reference_path = tmp_path / ('online-reference-' + str(number) + '.json')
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
                    for mode in ('lifespan', 'cli_configuration', 'cli_release'):
                        label = f'independent-{number}-{mode}'
                        stdout = await asyncio.to_thread(run_logged, tmp_path, label,
                            [str(python), '-I', '-B', '-c', PROBE, str(PORTS), str(source), mode, str(prefix)],
                            cwd=source, environment=environment, timeout=180)
                        results = [json.loads(line) for line in stdout.splitlines() if line.startswith('{"probe":')]
                        original, = [r for r in results if r['probe'] == 'sdk_restored_main']
                        independent, = [r for r in results if r['probe'] == 'independent_lifecycle']
                        assert original['release_reference'] == reference and original['mode'] == mode
                        assert original['profile'] == 'both' and original['src_module_count'] > 100
                        assert original['all_src_imports_inside_restored_release'] and original['shared_original_ports']
                        assert original['new_admission_enabled'] is False
                        assert original['sdk_execution_available'] and original['history_enabled']
                        assert independent['python_prefix'] == str(prefix.resolve()) and independent['services_closed']
                        assert independent['dependency_count'] == len(material['observations'][number]['dependencies'])
                        if mode != 'lifespan':
                            assert original['real_empty_queue_once']
                        assert await redis.xlen(stream) == 0 and await redis.xlen(stream + ':dead_letter') == 0
                        with postgres_connect(settings) as connection, connection.cursor() as cursor:
                            for table in (settings.database.postgres_tool_job_table, settings.database.postgres_agent_task_table):
                                cursor.execute(f'SELECT count(*) AS total FROM {table}')
                                assert cursor.fetchone()['total'] == 0
                        assert owned == []
                        observations.append({'reference': reference, **original, **independent})
            finally:
                # All these names come from this fixture's new UUID namespace.
                keys = {stream, stream + ':dead_letter'}
                keys.update(settings.orchestration.redis_task_outbox_streams.split(','))
                for key in keys:
                    assert key.startswith(settings.orchestration.agent_task_stream.rsplit(':', 1)[0] + ':')
                    assert await redis.xlen(key) == 0
                await redis.delete(*keys)
                await redis.aclose()
        (tmp_path / 'independent-lifecycle-result.json').write_text(json.dumps({
            'observations': observations, 'requirements_sha256': material['requirements_sha256'],
            'scope': 'real main/empty CLI, isolated stores and independent dependencies; no model, Runner or pending approval'},
            indent=2), encoding='utf-8')
