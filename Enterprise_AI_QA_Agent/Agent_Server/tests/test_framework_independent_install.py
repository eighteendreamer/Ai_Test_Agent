"""Two offline dependency installs must consume the same immutable releases."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

import pytest


ROOT = Path(__file__).resolve().parents[2]


def run_logged(directory, name, args, *, cwd, environment, timeout=300):
    result = subprocess.run(args, cwd=cwd, env=environment, capture_output=True, timeout=timeout)
    (directory / (name + '.stdout')).write_bytes(result.stdout)
    (directory / (name + '.stderr')).write_bytes(result.stderr)
    assert result.returncode == 0, (name, result.returncode,
        result.stdout.decode('utf-8', errors='replace'), result.stderr.decode('utf-8', errors='replace'))
    return result.stdout.decode('utf-8')


@pytest.mark.skipif(os.getenv('RUN_OFFLINE_RELEASE_INSTALL') != '1',
    reason='requires a complete hash-locked wheelhouse and two fresh isolated dependency installations')
def test_two_clean_environments_restore_and_import_committed_releases(tmp_path):
    # Bundled setuptools includes a deeply nested test egg. A normal pytest
    # directory under this Windows checkout exceeds MAX_PATH during ensurepip.
    # Keep independent environments in an owned short temporary directory;
    # all stdout/stderr and proof material remain in the original test folder.
    with tempfile.TemporaryDirectory(prefix='qa-install-') as environments:
        run_independent_installs(tmp_path, Path(environments))


def run_independent_installs(tmp_path, environments):
    wheelhouse = Path(os.environ['QA_RELEASE_WHEELHOUSE']).resolve(strict=True)
    assert wheelhouse.is_dir()
    empty = tmp_path / 'empty'
    empty.mkdir()
    environment = {name: os.environ[name] for name in ('SYSTEMROOT', 'WINDIR', 'PATH', 'TEMP', 'TMP') if name in os.environ}
    environment.update(PYTHONIOENCODING='utf-8', PIP_NO_INDEX='1', PIP_DISABLE_PIP_VERSION_CHECK='1')
    # Follow the native backup CLI's JSON Settings environment contract. A
    # source-only release intentionally contains no private .env file; imports
    # still need explicit deployment configuration, without starting services.
    environment.update({name.upper(): json.dumps(value) for name, value in {
        'database': {'redis_url': 'redis://127.0.0.1:1/0'},
        'storage': {'artifact_storage_backend': 'local', 'artifact_root_dir': str(empty / 'artifacts')},
        'security': {}, 'model': {}, 'frontend': {},
        'orchestration': {'redis_task_dispatch_enabled': False, 'redis_vector_enabled': False},
        'docker': {name: 'unused-offline-install' for name in (
            'docker_managed_container_prefix', 'docker_managed_volume_root', 'docker_redis_image',
            'docker_rustfs_image', 'docker_mysql_image', 'docker_postgres_image', 'docker_memgraph_image')},
        'mail': {'agently_cli_config_root': str(empty / 'unused-mail'), 'agently_auth_lock_ttl_seconds': 5,
            'agently_auth_lock_wait_seconds': .1, 'agently_auth_check_interval_seconds': .1},
    }.items()})
    environment['DATA_DIR'] = str(empty / 'data')
    lock = ROOT / 'requirements.lock'
    # Release archives preserve the exact committed blob. On Windows a
    # checkout with core.autocrlf=true exposes CRLF bytes in the worktree,
    # which must not change the lock identity used by an immutable release.
    lock_bytes = subprocess.check_output(
        ['git', 'cat-file', 'blob', 'HEAD:Enterprise_AI_QA_Agent/requirements.lock'],
        cwd=ROOT, timeout=30,
    )
    lock_hash = hashlib.sha256(lock_bytes).hexdigest()
    # Documentation-only commits do not constitute two runtime implementations.
    revisions = subprocess.run(['git', 'log', '-2', '--format=%H', '--', 'Agent_Server/src'],
        cwd=ROOT, capture_output=True, check=True, text=True, timeout=30).stdout.splitlines()
    assert len(revisions) == 2
    revision, previous = revisions
    pythons = []
    for name in ('producer', 'consumer'):
        destination = environments / name
        assert not destination.exists()
        run_logged(tmp_path, name + '-venv', [sys.executable, '-I', '-m', 'venv', str(destination)],
            cwd=empty, environment=environment)
        python = destination / ('Scripts/python.exe' if os.name == 'nt' else 'bin/python')
        pythons.append(python)
        run_logged(tmp_path, name + '-install', [str(python), '-I', '-m', 'pip', 'install',
            '--no-index', '--find-links', str(wheelhouse), '--only-binary=:all:', '--require-hashes',
            '-r', str(lock)], cwd=empty, environment=environment)
        run_logged(tmp_path, name + '-check', [str(python), '-I', '-m', 'pip', 'check'],
            cwd=empty, environment=environment)
        config = (destination / 'pyvenv.cfg').read_text(encoding='utf-8')
        (tmp_path / (name + '-pyvenv.cfg')).write_text(config, encoding='utf-8')
        assert 'include-system-site-packages = false' in config
    store = tmp_path / 'releases'
    export = r'''
import json, pathlib, sys
root, store = map(pathlib.Path, sys.argv[1:3])
sys.path.insert(0, str(root / 'Agent_Server'))
from src.runtime.framework_release_archive import archive_release
print(json.dumps([archive_release(root, store, revision=revision).model_dump(mode='json') for revision in sys.argv[3:]]))
'''
    references = json.loads(run_logged(tmp_path, 'producer-export', [str(pythons[0]), '-I', '-B', '-c', export,
        str(ROOT), str(store), previous, revision], cwd=empty, environment=environment))
    restore = r'''
import json, pathlib, sys
root, store, destination = map(pathlib.Path, sys.argv[1:4])
sys.path.insert(0, str(root / 'Agent_Server'))
from src.runtime.framework_release_archive import restore_release
reference = json.loads(sys.argv[4])
manifest = restore_release(store, reference, destination)
print(json.dumps({'source_revision': manifest.source_revision, 'dependency_count': len(manifest.environment['dependencies'])}))
'''
    inspect = r'''
import dataclasses, importlib.metadata, json, pathlib, sys
root, store = map(pathlib.Path, sys.argv[1:3])
reference = json.loads(sys.argv[3])
sys.path.insert(0, str(root / 'Agent_Server'))
from src.runtime.framework_release_archive import require_installed_release
manifest = require_installed_release(root, store, reference)
from src.runtime.framework_worker_capabilities import FrameworkWorkerCapabilities
caps = FrameworkWorkerCapabilities.from_release(store, reference, deepagents_available=True)
from src.main import app
from src.cli import run_agent_v2_worker, run_case_planning_worker
from langchain_core.language_models.fake_chat_models import FakeMessagesListChatModel
from langchain_core.messages import AIMessage, HumanMessage
from deepagents import create_deep_agent
class Model(FakeMessagesListChatModel):
    def bind_tools(self, tools, **kwargs): return self
graph = create_deep_agent(model=Model(responses=[AIMessage(content='independent fixture answer')]), tools=[])
result = graph.invoke({'messages': [HumanMessage(content='independent fixture question')]})
assert result['messages'][-1].content == 'independent fixture answer'
for name, module in list(sys.modules.items()):
    if name == 'src' or name.startswith('src.'):
        path = getattr(module, '__file__', None)
        if path: assert pathlib.Path(path).resolve().is_relative_to(root), name
prefix = pathlib.Path(sys.prefix).resolve()
for distribution in importlib.metadata.distributions():
    assert pathlib.Path(distribution.locate_file('')).resolve().is_relative_to(prefix), distribution.metadata['Name']
capabilities = dataclasses.asdict(caps)
capabilities['release_reference'] = caps.release_reference.model_dump(mode='json')
print(json.dumps({'source_revision': manifest.source_revision, 'application_title': app.title,
    'capabilities': capabilities, 'dependencies': manifest.environment['dependencies'],
    'independent_prefix': str(prefix), 'native_reply': result['messages'][-1].content}))
'''
    observations = []
    for number, reference in enumerate(references):
        destination = tmp_path / ('installed-' + str(number))
        run_logged(tmp_path, f'consumer-restore-{number}', [str(pythons[1]), '-I', '-B', '-c', restore,
            str(ROOT), str(store), str(destination), json.dumps(reference)], cwd=empty, environment=environment)
        assert (destination / 'requirements.lock').read_bytes() == lock_bytes
        observed = json.loads(run_logged(tmp_path, f'consumer-inspect-{number}',
            [str(pythons[1]), '-I', '-B', '-c', inspect, str(destination), str(store), json.dumps(reference)],
            cwd=empty, environment=environment))
        assert observed['source_revision'] == reference['source_revision']
        assert observed['capabilities']['release_reference'] == reference
        observations.append(observed)
    assert references[0]['archive_sha256'] != references[1]['archive_sha256']
    assert observations[0]['dependencies'] == observations[1]['dependencies']
    assert hashlib.sha256(lock_bytes).hexdigest() == lock_hash
    (tmp_path / 'independent-install-result.json').write_text(json.dumps({'references': references,
        'observations': observations, 'requirements_sha256': lock_hash,
        'scope': 'fresh dependency installs and source-only import/native graph; no services, provider, domain Runner or full E4'},
        indent=2), encoding='utf-8')
