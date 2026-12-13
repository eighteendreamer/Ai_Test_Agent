"""Real API/Worker/object storage and independent capture/scoring CLIs.

The official SDK talks only to a controlled loopback provider. This verifies
captured facts and their consumers, not independent model discovery quality.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis

from scripts.code_review_quality_gate import digest, load_dataset, read_sources
from src.core.config import FrameworkMessageSubmissionPolicy
from src.infrastructure.model_config_store import MySQLModelConfigStore
from src.infrastructure.postgres_runtime import postgres_connect
from src.infrastructure.redis_task_queue import RedisTaskQueue
from src.runtime.postgres_task_outbox import PostgresTaskOutbox
from src.schemas.model_config import ModelCapabilitiesOverride
from src.schemas.settings import ModelConfigUpdateRequest
from tests import test_framework_chat_models as providers
from tests.framework_manifest_trial import require_settled_trial, trial_redis_state
from tests.test_execution_worker_cli import (
    child_environment, configure_live_rustfs, free_port, isolated_runtime, wait_api,
)
from tests.test_framework_release_binding import current_source_release


pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE_EXECUTION_CLI_TESTS") != "1",
    reason="requires existing PG/MySQL/RustFS, an empty explicitly assigned Redis DB, and owned CLI processes")
ROOT = Path(__file__).resolve().parents[1]
DATASET = ROOT / "tests/fixtures/code_review_quality_v1.json"
SOURCE = "src/application/deep_agents/read_only_backend.py"


def original_rows(settings):
    with postgres_connect(settings) as conn, conn.cursor() as cur:
        # Read every table in this fixture's freshly created database. The API
        # is stopped first; a capture must not mutate even auxiliary journals.
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        cur.execute("SELECT schemaname,tablename FROM pg_tables WHERE schemaname NOT LIKE 'pg_%%' ORDER BY 1,2")
        tables = cur.fetchall()
        result = {}
        for table in tables:
            from psycopg import sql

            relation = sql.Identifier(table['schemaname'], table['tablename']).as_string()
            cur.execute(f"SELECT to_jsonb(row) AS record FROM {relation} AS row ORDER BY to_jsonb(row)::text")
            result[relation] = [row['record'] for row in cur.fetchall()]
        return result


async def retain_quality_runtime_observation(directory, settings, objects, *, bucket, keys):
    """Copy owned test facts before cleanup; never a completion/recovery proof.

    Reference: original_rows and isolated_runtime's postgres-finally observation.
    Keep all original checkpoint/ledger rows and object bytes so a rejected
    result can be diagnosed without repeating a configured provider request.
    """
    folder = directory / "quality-runtime-evidence"
    folder.mkdir()
    rows = original_rows(settings)
    row_bytes = json.dumps(rows, ensure_ascii=False, sort_keys=True,
        separators=(",", ":")).encode("utf-8")
    (folder / "postgres-rows.json").write_bytes(row_bytes)
    files = []
    for index, key in enumerate(sorted(keys)):
        uri = "rustfs://" + bucket + "/" + key
        saved = await objects.read_object_uri(uri)
        raw = saved["content"]
        name = f"object-{index:04d}.bin"
        (folder / name).write_bytes(raw)
        files.append({"source_uri": uri, "path": name, "size_bytes": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest()})
    # Copying evidence must not alter any of the fixture database's facts.
    assert original_rows(settings) == rows
    manifest = {"scope": "read_only_test_observation", "authoritative": False,
        "postgres_rows_sha256": hashlib.sha256(row_bytes).hexdigest(),
        "objects": files, "release_ready": False}
    (folder / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


async def remove_quality_redis_state(redis, settings, stream, session_ids):
    """The initial empty DB check cannot establish ownership of later writes."""
    owned = trial_redis_state(settings, session_ids)
    if stream:
        owned.extend([stream, stream + ":dead_letter"])
    await require_settled_trial(redis, settings)
    present = [key for key in owned if await redis.exists(key)]
    if present:
        await redis.delete(*present)
    assert not await redis.exists(*owned)
    return sorted(present)


async def execute_frozen_review_case(
    tmp_path, current_source_release, *, case_index, model_payload, capture_kind,
    provider_scope, before_worker=None, validate_capture=None,
    review_content="Read the frozen file and review only its two catalogued sampling contracts.",
    max_calls_per_case=4,
):
    """Use the original isolated API/Worker and read-only capture path.

    The caller supplies a model configuration and separately checks provider
    facts. A capture label is an operator declaration, not authentication or
    independent adjudication. This helper does not select a shared model.
    """
    redis_url = os.getenv("QA_ISOLATED_RUNTIME_REDIS_URL", "").strip()
    assert redis_url, "explicitly assign an empty test Redis database; no container is started"
    redis = Redis.from_url(redis_url)
    assert await redis.dbsize() == 0, "this fixture requires an empty assigned logical database"
    own_client = await redis.client_id()
    selected_db = int(redis.connection_pool.connection_kwargs.get("db", 0))
    assert not [client for client in await redis.client_list()
        if int(client['db']) == selected_db and int(client['id']) != own_client]
    dataset = load_dataset(DATASET)
    case = dataset["cases"][case_index]
    source = tmp_path / "project" / SOURCE
    source.parent.mkdir(parents=True)
    source.write_bytes(read_sources(case, ROOT)[SOURCE].encode('utf-8'))
    source_sha = hashlib.sha256(source.read_bytes()).hexdigest()
    evidence = {'scope': provider_scope, 'capture_kind': capture_kind,
        'case_id': case['case_id'], 'release_ready': False}
    settings = stream = None
    session_ids = []
    try:
        async with isolated_runtime(tmp_path, redis_url=redis_url) as (settings, processes, _, objects, owned_objects):
            configure_live_rustfs(settings)
            bucket = 'quality-cli-' + uuid4().hex[:20]
            settings.storage.rustfs_bucket = bucket
            object_client = objects._rustfs_client()
            with pytest.raises(object_client.exceptions.ClientError) as missing:
                object_client.head_bucket(Bucket=bucket)
            assert missing.value.response['ResponseMetadata']['HTTPStatusCode'] == 404
            object_client.create_bucket(Bucket=bucket)
            queue = None
            try:
                release_store, reference = current_source_release
                reference_path = tmp_path / 'release.json'
                reference_path.write_text(reference.model_dump_json(), encoding='utf-8')
                for key in ('enabled', 'checkpoint_enabled', 'new_turns_enabled', 'read_only_filesystem_enabled',
                    'governed_tools_enabled', 'structured_output_enabled'):
                    setattr(settings.deep_agents, key, True)
                settings.deep_agents.pilot_mode_keys = ['code_review']
                settings.deep_agents.release_store = release_store
                settings.deep_agents.release_reference = reference_path
                settings.deep_agents.message_submission_policy = FrameworkMessageSubmissionPolicy(
                    checkpoint_namespace='quality-cli:v2', max_calls=max_calls_per_case,
                    max_tokens=1_000_000, deadline_seconds=300)
                stream = 'qa:test:' + uuid4().hex + ':quality:v2'
                settings.orchestration.agent_task_v2_stream = stream
                settings.orchestration.agent_task_v2_consumer_group = 'quality-' + uuid4().hex[:16]
                models = MySQLModelConfigStore(settings)
                models.initialize()
                model = models.upsert(model_payload)
                marker = {'dataset_sha256': digest(dataset), 'case_id': case['case_id'],
                    'files': {key: item['sha256'] for key, item in case['files'].items()},
                    'environment_sha256': digest({'release': reference.model_dump(mode='json'),
                        'provider': provider_scope, 'storage': 'real configured RustFS'})}
                processes.env = child_environment(settings)
                port = free_port()
                api = processes.start('quality-api', '-m', 'uvicorn', 'src.main:app', '--host', '127.0.0.1', '--port', str(port))
                queue = RedisTaskQueue(settings.database.redis_url, stream=settings.orchestration.agent_task_v2_stream,
                    group=settings.orchestration.agent_task_v2_consumer_group, socket_timeout_seconds=1)
                await queue.connect()
                async with httpx.AsyncClient(base_url=f'http://127.0.0.1:{port}/api/v1', timeout=60) as client:
                    await wait_api(client, api)

                    async def post(path, body, expected):
                        response = await client.post(path, json=body)
                        assert response.status_code == expected, (response.status_code, response.text)
                        return response.json()

                    project = await post('/projects', {'project_key': 'quality-' + uuid4().hex,
                        'name': 'Frozen historical quality fixture'}, 201)
                    session = await post('/sessions', {'title': 'Frozen review', 'mode_key': 'code_review',
                        'project_id': project['id'], 'preferred_model': model.key, 'selected_agent': 'code-review-agent'}, 200)
                    session_ids.append(session['id'])
                    accepted = await post(f"/sessions/{session['id']}/messages", {
                        'content': review_content,
                        'mode_key': 'code_review', 'agent_key': 'code-review-agent', 'model_key': model.key,
                        'context': {'project_source': {'source_type': 'local', 'root_path': str(source.parents[3])},
                            'review_quality': marker}}, 202)
                    task = accepted['task']
                    if before_worker is not None:
                        before_worker()
                    await PostgresTaskOutbox(settings).relay_once(queue, limit=10)
                    worker = processes.start('quality-worker', '-m', 'src.cli.run_agent_v2_worker', '--once',
                        '--worker-id', 'quality-worker', '--release-store', str(release_store),
                        '--release-reference', str(reference_path))
                    assert await processes.wait(worker, timeout=300) == 0
                    completed = await client.get('/sessions/' + session['id'])
                    assert completed.status_code == 200 and completed.json()['status'] == 'completed'
                    snapshots = await client.get(f"/sessions/{session['id']}/snapshots?include_graph_state=true&limit=1")
                    assert snapshots.status_code == 200
                    graph_state = snapshots.json()[0]['graph_state']
                await processes.stop(api)
                before = original_rows(settings)
                captures = []
                for index in range(2):
                    output = tmp_path / ('capture-' + str(index))
                    child = processes.start('quality-capture-' + str(index), '-m', 'scripts.capture_code_review_quality',
                        '--dataset', str(DATASET), '--case-id', case['case_id'], '--task-id', task['id'],
                        '--session-id', session['id'], '--capture-kind', capture_kind, '--output-root', str(output))
                    assert await processes.wait(child, timeout=90) == 0
                    capture_path, = output.glob('*/captures.json')
                    capture, = json.loads(capture_path.read_text(encoding='utf-8'))
                    captures.append(capture)
                    report = json.loads((capture_path.parent / 'report.json').read_text())
                    assert report['status'] == 'exported' and report['release_ready'] is False
                    assert report['run_id'] == capture_path.parent.name
                    assert report['capture_tool_sha256'] == hashlib.sha256((ROOT / 'scripts/capture_code_review_quality.py').read_bytes()).hexdigest()
                    assert capture['result'] == graph_state['model_response_summary']['structured_result']
                    assert capture['origin']['project_id'] == project['id']
                    if validate_capture is not None:
                        observation = json.loads((capture_path.parent / 'observation.json').read_text(encoding='utf-8'))
                        assert observation['capture_sha256'] == report['capture_sha256'] == digest(capture)
                        validate_capture(capture, output_tokens_by_call=observation['output_tokens_by_call'],
                            repeated_terminal_usage_by_call=observation['repeated_terminal_usage_by_call'])
                    if index == 0:
                        source.unlink()  # Exact fixture-owned source; export must use persisted facts.
                assert captures[0] == captures[1] and original_rows(settings) == before
                score_output = tmp_path / 'scored'
                score = processes.start('quality-scorer', '-m', 'scripts.code_review_quality_gate', '--dataset', str(DATASET),
                    '--captures', str(capture_path), '--output-root', str(score_output))
                assert await processes.wait(score, timeout=90) == 2
                report_path, = score_output.glob('*/report.json')
                scored = json.loads(report_path.read_text())
                assert scored['status'] == 'partial' and scored['release_ready'] is False
                selected, = [item for item in scored['cases'] if item['case_id'] == case['case_id']]
                assert selected['status'] == 'pending_adjudication' and selected['origin'] == captures[0]['origin']
                assert original_rows(settings) == before
                evidence.update(capture_sha256=digest(captures[0]), source_sha256=source_sha,
                    original_rows_sha256=digest(before), model_requests=captures[0]['measurements']['model_calls'], measurements=captures[0]['measurements'],
                    origin=captures[0]['origin'], score_status=scored['status'])
            finally:
                await processes.close()
                if queue is not None:
                    await queue.close()
                # This unique bucket was proven absent then created by this fixture.
                keys = [item['Key'] for page in object_client.get_paginator('list_objects_v2').paginate(Bucket=bucket)
                    for item in page.get('Contents', [])]
                retained = await retain_quality_runtime_observation(tmp_path, settings, objects,
                    bucket=bucket, keys=keys)
                evidence['retained_object_count'] = len(retained['objects'])
                evidence['retained_postgres_rows_sha256'] = retained['postgres_rows_sha256']
                evidence['owned_objects_removed'] = len(keys)
                for key in keys:
                    await objects.delete_object_uri('rustfs://' + bucket + '/' + key)
                assert object_client.list_objects_v2(Bucket=bucket).get('KeyCount', 0) == 0
                object_client.delete_bucket(Bucket=bucket)
    finally:
        try:
            if settings is not None:
                evidence['owned_redis_keys_removed'] = await remove_quality_redis_state(
                    redis, settings, stream, session_ids)
                evidence['remaining_redis_keys'] = await redis.dbsize()
                assert evidence['remaining_redis_keys'] == 0, 'Unattributed Redis state preserved'
        finally:
            await redis.aclose()
            (tmp_path / 'quality-cli-evidence.json').write_text(json.dumps(evidence, indent=2), encoding='utf-8')
    return captures[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("case_index", [0, 1])
async def test_real_api_result_reaches_independent_capture_and_score_without_reexecution(
    tmp_path, current_source_release, monkeypatch, case_index,
):
    broken = case_index == 0
    guidance = {"schema_version": 1, "scope": "cognitive_guidance_only",
        "summary": "The prefix decoder rejects split UTF-8; sampling also reads the whole file first."
            if broken else "Neither catalogued sampling defect remains in the fixed source.",
        "evidence_refs": [SOURCE + ":89-91", SOURCE + ":84"] if broken else [],
        "limitations": ["Controlled protocol answer; independent quality assessment is still required."]}
    original_reply = providers._reply

    def reply(transport):
        response = original_reply(transport)
        assert len(requests) in {1, 2}
        response['id'] = 'quality-cli-' + str(len(requests))
        if len(requests) == 1:
            calls = [{"id": "frozen-source", "name": "read_file", "args": {"file_path": "/" + SOURCE}}]
        else:
            tool, = [item for item in requests[-1]['body']['messages'] if item['role'] == 'tool']
            assert ("sample.decode" if broken else "getincrementaldecoder") in tool['content']
            calls = [{"id": "frozen-guidance", "name": "FrameworkCognitiveResult", "args": guidance}]
        response['choices'][0].update(finish_reason='tool_calls', message={'role': 'assistant', 'content': '',
            'tool_calls': [{'id': item['id'], 'type': 'function', 'function': {'name': item['name'],
                'arguments': json.dumps(item['args'])}} for item in calls]})
        return response

    monkeypatch.setattr(providers, '_reply', reply)
    with providers._provider('openai_chat_completions') as (url, requests):
        def before_worker():
            assert not requests

        def validate_capture(capture, *, output_tokens_by_call, repeated_terminal_usage_by_call):
            assert output_tokens_by_call == [3, 3]
            assert repeated_terminal_usage_by_call == [None, None]
            assert capture['result'] == guidance and len(requests) == 2
            assert capture['measurements']['model_calls'] == 2
            assert capture['measurements']['input_tokens'] == 14 and capture['measurements']['output_tokens'] == 6

        await execute_frozen_review_case(tmp_path, current_source_release, case_index=case_index,
            model_payload=ModelConfigUpdateRequest(model_name='quality-local-cli', provider='openai',
                transport='openai_chat_completions', base_url=url, api_key=uuid4().hex, is_active=True,
                use_provider_defaults=False, capability_overrides=ModelCapabilitiesOverride(streaming=False),
                max_output_tokens=2048), capture_kind='local_synthetic',
            provider_scope='real API + independent Worker/capture/scorer + real PG/MySQL/Redis/RustFS; controlled local provider',
            before_worker=before_worker, validate_capture=validate_capture)
        assert len(requests) == 2
