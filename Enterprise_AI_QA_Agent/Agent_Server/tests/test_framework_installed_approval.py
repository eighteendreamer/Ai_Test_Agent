"""Independent installed releases consume the original main/CLI approval chain."""
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
from psycopg import sql
from redis.asyncio import Redis

from src.core.config import get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.framework_release_archive import FrameworkReleaseReference
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_main,
)
from tests.test_execution_worker_cli import Processes, child_environment, isolated_runtime
from tests.test_framework_independent_install import ROOT, run_logged
from tests.test_framework_installed_lifecycle import installed_releases


pytestmark = pytest.mark.skipif(any(os.getenv(name) != "1" for name in (
    "RUN_INSTALLED_RELEASE_APPROVAL", "RUN_LIVE_EXECUTION_CLI_TESTS")),
    reason="requires explicit independent installs and authorized isolated main/CLI services")

ENTRY = r'''
import importlib, importlib.metadata, json, pathlib, runpy, sys, time
started = time.monotonic()
source, prefix, store, reference, output, module, *arguments = sys.argv[1:]
source, prefix, output = pathlib.Path(source).resolve(), pathlib.Path(prefix).resolve(), pathlib.Path(output)
assert sys.flags.isolated and sys.dont_write_bytecode
assert pathlib.Path(sys.prefix).resolve() == prefix != pathlib.Path(sys.base_prefix).resolve()
sys.path.insert(0, str(source / 'Agent_Server'))
# Original main/CLI runs its full require_installed_release preflight. Repeating
# that expensive verifier here would consume the API's original readiness bound.
reference = json.loads(reference)
importlib.import_module('src.main')
def observe(phase):
    from src.core.config import get_settings
    import os
    settings = get_settings()
    config = settings.deep_agents
    from urllib.parse import urlsplit
    sdk_config = pathlib.Path(os.environ['ANTHROPIC_CONFIG_DIR']).resolve()
    assert sdk_config.is_dir() and not any(sdk_config.iterdir())
    assert sdk_config.parent == output.parent.resolve()
    distributions = list(importlib.metadata.distributions())
    for distribution in distributions:
        assert pathlib.Path(distribution.locate_file('')).resolve().is_relative_to(prefix), distribution.metadata['Name']
    paths = [pathlib.Path(value.__file__).resolve() for key, value in sys.modules.copy().items()
        if (key == 'src' or key.startswith('src.')) and getattr(value, '__file__', None)]
    assert len(paths) > 100 and all(path.is_relative_to(source) for path in paths)
    output.write_text(json.dumps({'phase': phase, 'source_revision': reference['source_revision'],
        'prefix': str(prefix), 'source_root': str(source), 'dependency_count': len(distributions),
        'src_module_count': len(paths), 'module': module,
        'new_turns_enabled': config.new_turns_enabled,
        'runtime_identity': {'postgres_user': settings.database.postgres_user,
            'mysql_user': settings.database.mysql_user,
            'redis_user': urlsplit(settings.database.redis_url).username,
            'redis_observer_user': urlsplit(settings.database.redis_metrics_url or settings.database.redis_url).username,
            'postgres_preinitialized_components': settings.database.postgres_preinitialized_components,
            'mysql_preinitialized_components': settings.database.mysql_preinitialized_components,
            'checkpoint_auto_setup': config.checkpoint_auto_setup},
        'message_policy_configured': config.message_submission_policy is not None,
        'case_policy_configured': config.controlled_case_submission_policy is not None,
        'anthropic_config_dir': str(sdk_config), 'anthropic_config_empty': True,
        'elapsed_seconds': time.monotonic() - started,
        'release_reference': reference}, indent=2), encoding='utf-8')
observe('imports_checked')
sys.argv = [module, *arguments]
try:
    runpy.run_module(module, run_name='__main__', alter_sys=True)
finally:
    observe('returned')
'''


class ReleaseProcesses(Processes):
    def __init__(self, directory, settings, *, python, source, store, reference):
        super().__init__(directory, settings, python=python, source_root=source / "Agent_Server")
        self.source, self.store, self.reference = source, store, reference
        self.setting_fields = set(type(settings).model_fields)
        self.sdk_config = directory / "anthropic-config"
        self.sdk_config.mkdir(exist_ok=True)

    def start(self, name, *args):
        assert args[:1] == ("-m",), args
        # Same explicit Settings contract as §521; no private .env/PYTHONPATH or
        # Agent site-packages can participate in the isolated child imports.
        self.env = {key: value for key, value in self.env.items()
            if key.lower() in self.setting_fields | {"systemroot", "windir", "path", "temp", "tmp"}}
        self.env["PYTHONIOENCODING"] = "utf-8"
        # Locked anthropic credentials._config_dir checks this before its
        # Path.home fallback, even with an explicit API key. Use an owned empty
        # directory; never inherit the user's profile or credentials directory.
        self.env["ANTHROPIC_CONFIG_DIR"] = str(self.sdk_config.resolve())
        return super().start(name, "-I", "-B", "-c", ENTRY, str(self.source),
            str(Path(self.python).parent.parent), str(self.store), json.dumps(self.reference),
            str(self.directory / (name + ".release.json")), *args[1:])


def database_originals(settings):
    """Read all rows, including native checkpoint/pending writes and attempts."""
    with postgres_connect(settings) as connection, connection.cursor() as cursor:
        cursor.execute("SELECT schemaname,tablename FROM pg_tables "
            "WHERE schemaname NOT IN ('pg_catalog','information_schema') ORDER BY schemaname,tablename")
        tables = cursor.fetchall()
        result = {}
        for table in tables:
            cursor.execute(sql.SQL("SELECT to_jsonb(t) AS row FROM {} t ORDER BY to_jsonb(t)::text").format(
                sql.Identifier(table["schemaname"], table["tablename"])))
            result[table["schemaname"] + "." + table["tablename"]] = [row["row"] for row in cursor.fetchall()]
        return result


async def build_installed_release_pair(tmp_path, installed_releases, *, revision=None):
    evidence, material, pythons, prefixes = installed_releases
    # §522 found a real formatter omission in both immutable historical
    # releases. Build this committed fix in the independently installed
    # producer, then let the other unchanged dependency environment consume it.
    if revision is None:
        revision = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT,
            capture_output=True, check=True, text=True).stdout.strip()
    store, newer_source = tmp_path / "releases", tmp_path / "newer-source"
    store.mkdir()
    old = material["references"][0]
    archive = old["archive_sha256"] + ".zip"
    shutil.copyfile(evidence / "releases" / archive, store / archive)
    build = r'''
import json, pathlib, sys
root, store, source = map(pathlib.Path, sys.argv[1:4])
sys.path.insert(0, str(root / 'Agent_Server'))
from src.runtime.framework_release_archive import archive_release, restore_release
reference = archive_release(root, store, revision=sys.argv[4])
manifest = restore_release(store, reference, source)
print(json.dumps({'reference': reference.model_dump(mode='json'),
    'dependencies': manifest.environment['dependencies'], 'prefix': sys.prefix}))
'''
    stdout = await asyncio.to_thread(run_logged, tmp_path, "producer-current-release",
        [str(pythons[0]), "-I", "-B", "-c", build, str(ROOT), str(store), str(newer_source), revision],
        cwd=tmp_path, environment=child_environment(get_settings()))
    built = json.loads(stdout)
    assert built["prefix"] == str(prefixes[0])
    assert built["dependencies"] == material["observations"][1]["dependencies"]
    assert built["reference"]["source_revision"] == revision
    assert built["reference"]["archive_sha256"] != old["archive_sha256"]
    references = [old, built["reference"]]
    sources = [evidence / "installed-0", newer_source]
    return store, references, sources


@pytest.mark.asyncio
async def test_new_independent_release_defers_old_approval_and_bound_release_finishes(
        tmp_path,installed_releases,*,runtime_factory=isolated_runtime,before_worker_probe=None,
        submission_deadline_seconds=300,release_pair=None):
    evidence, material, pythons, prefixes = installed_releases
    if release_pair is None:
        release_pair = await build_installed_release_pair(tmp_path, installed_releases)
    store, references, sources = release_pair
    observations = []
    selected = []

    def process_factory(directory, settings):
        processes = ReleaseProcesses(directory, settings, python=pythons[0], source=sources[0],
            store=store, reference=references[0])
        selected.append(processes)
        return processes

    @asynccontextmanager
    async def runtime(directory):
        async with runtime_factory(directory, processes_factory=process_factory) as ports:
            yield ports

    async def before_worker(step, settings, processes, queue, sends, phases):
        if step != 1:
            return
        # New intake is now disabled; the already frozen binding still has to
        # finish through its compatible release and original persisted policy.
        resumed = settings.model_copy(deep=True)
        resumed.deep_agents.new_turns_enabled = False
        resumed.deep_agents.message_submission_policy = None
        resumed.deep_agents.controlled_case_submission_policy = None
        processes.env = child_environment(resumed)
        other_path = tmp_path / "incompatible-reference.json"
        other_path.write_text(json.dumps(references[1]), encoding="utf-8")
        other = resumed.model_copy(deep=True)
        other.deep_agents.release_reference = other_path
        mismatch = ReleaseProcesses(tmp_path, other, python=pythons[1], source=sources[1],
            store=store, reference=references[1])
        before = database_originals(settings)
        (tmp_path / "incompatible-database-before.json").write_text(json.dumps(before, indent=2), encoding="utf-8")
        requests = len(sends)
        async with Redis.from_url(settings.database.redis_url) as redis:
            entries = await redis.xrange(queue.stream)
            try:
                child = mismatch.start("sdk-v2-incompatible", "-m", "src.cli.run_agent_v2_worker",
                    "--once", "--worker-id", "sdk-v2-incompatible",
                    "--release-store", str(store), "--release-reference", str(other_path))
                assert await mismatch.wait(child, timeout=180) == 0
            finally:
                await mismatch.close()
            after = database_originals(settings)
            (tmp_path / "incompatible-database-after.json").write_text(json.dumps(after, indent=2), encoding="utf-8")
            assert after == before, "A different release must defer before changing any business/native row"
            assert len(sends) == requests and phases == ["planning", "graph_tool"]
            assert await redis.xrange(queue.stream) == entries
            assert len(await queue.pending()) == 1
            assert await redis.xlen(queue.stream + ":dead_letter") == 0
        stderr = (tmp_path / "sdk-v2-incompatible.stderr").read_text(encoding="utf-8")
        assert "framework_release_artifact_unavailable" in stderr and "redis_task_deferred" in stderr
        observations.append({"step": "old_approval_deferred", "unchanged_table_count": len(before),
            "bound_revision": references[0]["source_revision"], "deferred_by_revision": references[1]["source_revision"],
            "provider_requests": requests, "pending": 1,
            "reason": "framework_release_artifact_unavailable"})
        if before_worker_probe is not None:
            await before_worker_probe(settings,processes,queue,sends,phases,references)

    await run_main(tmp_path, (store, sources[0], FrameworkReleaseReference.model_validate(references[0])),
        "approved", "openai_chat_completions", runtime_factory=runtime, before_worker=before_worker,
        submission_deadline_seconds=submission_deadline_seconds)
    assert len(selected) == len(observations) == 1
    proofs = {path.name: json.loads(path.read_text(encoding="utf-8"))
        for path in tmp_path.glob("*.release.json")}
    assert len(proofs) == 7
    for name, proof in proofs.items():
        number = 1 if name == "sdk-v2-incompatible.release.json" else 0
        assert proof["release_reference"] == references[number]
        assert proof["prefix"] == str(prefixes[number])
        assert proof["source_root"] == str(sources[number])
        assert proof["dependency_count"] == len(material["observations"][number]["dependencies"])
        assert proof["src_module_count"] > 100
        assert proof["phase"] == ("imports_checked" if name == "sdk-main-api.release.json" else "returned")
        stderr = (tmp_path / name.replace(".release.json", ".stderr")).read_text(encoding="utf-8")
        assert "framework_release_preflight_verified" in stderr
        assert references[number]["source_revision"] in stderr
        assert references[number]["archive_sha256"] in stderr
    (tmp_path / "installed-approval-result.json").write_text(json.dumps({
        "installation_evidence": str(evidence), "references": references,
        "processes": proofs, "deferred": observations,
        "scope": "independent installed original main/CLI; controlled loopback SDK, original native messages and App"},
        indent=2), encoding="utf-8")
