"""Two Sessions, official checkpoint scopes and one explicit v2 restore CLI."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from redis.asyncio import Redis

from src.api.routes.sessions import router
from src.application.artifacts.artifact_storage_service import ArtifactStorageService
from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.application.runtime.tool_job_service import ToolJobService
from src.runtime.framework_backup_manifest import FrameworkBackupManifest, verify_backup_manifest, write_backup_manifest
from src.runtime.framework_consistent_backup import write_backup_closure
from src.runtime.framework_database_backup_inventory import (
    capture_database_backup_inventory, write_database_backup_inventory, backup_database_inventory_objects,
    backup_postgres_recovery_point,
)
from src.runtime.framework_mysql_backup import backup_mysql_tables, validate_mysql_restore_target
from src.runtime.framework_local_file_backup import backup_local_files
from src.runtime.framework_redis_backup import backup_redis_keys
from src.runtime.postgres_tool_job_store import PostgresToolJobStore
from src.schemas.runtime_binding import RuntimeCheckpointSource
from src.schemas.tool_job import ToolArtifactRecord, ToolJobRecord, ToolJobStatus
from tests.framework_backup_trial import mysql_table_hashes
from tests.test_agent_task_dispatch import harness, build_services
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_consistent_backup import model_reference_harness
from tests.test_framework_database_backup_inventory import inventory_harness
from tests.test_framework_mysql_backup import mysql_pair, mysql_tools, populate
from tests.test_framework_postgres_backup import backup_databases, postgres_commands, database_rows


pytestmark=pytest.mark.skipif(any(os.getenv(name)!='1' for name in (
    'RUN_LIVE_POSTGRES_TESTS','RUN_LIVE_REDIS_TESTS','RUN_LIVE_MYSQL_BACKUP_TESTS','RUN_LIVE_RUSTFS_TESTS')),
    reason='requires existing authorized four-store services and native tools; starts no service')


@pytest.mark.asyncio
async def test_v2_cli_restores_database_inventory_objects_and_all_checkpoint_scopes(
    inventory_harness,backup_databases,postgres_commands,mysql_pair,mysql_tools,tmp_path,
):
    sample=inventory_harness
    h=sample.h
    empty_uri=next(uri for uri in sample.object_contents if uri.endswith('/artifact-first.json'))
    sample.object_contents[empty_uri]=b''
    mysql_source,mysql_target=mysql_pair
    tables=populate(mysql_source)
    source=h.settings.model_copy(deep=True)
    source.database.mysql_database=mysql_source.database.mysql_database
    source.storage.rustfs_endpoint=os.getenv('QA_LIVE_RUSTFS_ENDPOINT',source.storage.rustfs_endpoint)
    artifact_root=tmp_path/'artifacts'
    local_path=artifact_root/'session'/'turn'/'original.bin'
    local_path.parent.mkdir(parents=True)
    local_content=b'\x00original-local-artifact\xff'
    local_path.write_bytes(local_content)
    source.storage.artifact_root_dir=str(artifact_root)
    # Keep the inventory fixture's minimal rows, but make the selected source
    # use the production store/schema so the download consumes actual PG rows.
    source.database.postgres_tool_artifact_table += '_full'
    source.database.postgres_tool_job_table=source.database.postgres_tool_artifact_table+'_jobs'
    jobs=PostgresToolJobStore(source)
    await jobs.initialize()
    now=datetime.now(timezone.utc)
    artifacts=[]
    for session_id,artifact_id in sample.artifacts.items():
        uri=next(uri for uri in sample.object_contents if uri.endswith('/'+artifact_id+'.json'))
        artifacts.append((session_id,artifact_id,uri))
    local_id='local-'+h.prefix
    artifacts.append((h.session_id,local_id,str(local_path)))
    for session_id,artifact_id,artifact_path in artifacts:
        job=ToolJobRecord(id='job-'+artifact_id,session_id=session_id,turn_id='archive-fixture',
            trace_id='archive-fixture',call_id='call-'+artifact_id,tool_key='archive-fixture',tool_name='Archive fixture',
            status=ToolJobStatus.completed,created_at=now,updated_at=now)
        await jobs.save_job(job)
        await jobs.save_artifact(ToolArtifactRecord(id=artifact_id,tool_job_id=job.id,session_id=session_id,
            turn_id=job.turn_id,trace_id=job.trace_id,tool_key=job.tool_key,artifact_type='evidence',
            path=artifact_path,created_at=now))
    target=source.model_copy(deep=True)
    target.database.postgres_database=backup_databases.target_name
    target.database.mysql_database=mysql_target.database.mysql_database
    storage=ArtifactStorageService(source)
    redis=Redis.from_url(source.database.redis_url,decode_responses=False)
    keys=[h.prefix+':v2:binary',h.prefix+':v2:absent']
    restored_provider=DeepAgentCheckpointProvider(target)
    try:
        await asyncio.to_thread(storage._rustfs_client().head_bucket,Bucket=source.storage.rustfs_bucket)
        for uri,content in sample.object_contents.items():
            assert uri.startswith(f'rustfs://{source.storage.rustfs_bucket}/codex-database-inventory/')
            await storage.store_uploaded_bytes(content=content,filename='original.json',object_prefix='',
                object_name=uri.split('/',3)[3],content_type='application/json')
        await redis.set(keys[0],b'\x00original-v2-delivery\xff')
        original_redis={key:(await redis.dump(key),await redis.pexpiretime(key)) for key in keys}
        producer=RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={'owner_token'}))
        async with h.provider.open(source=producer) as reader:
            original_checkpoint=await reader.aget_tuple(sample.root)
        # No test Worker/API/relay exists. Close the only original saver before
        # capturing the stopped fixture's snapshot/archives.
        await h.provider.close()
        pg_before=await asyncio.to_thread(database_rows,source)
        mysql_before=await asyncio.to_thread(mysql_table_hashes,mysql_source,tables)
        pg,facts,closure=await asyncio.to_thread(backup_postgres_recovery_point,source,tmp_path/'postgres.dump',
            source=producer,checkpoint_config=sample.root,dump_command=postgres_commands[0])
        assert closure.schema_version==5 and facts.schema_version==4
        assert facts.model_call_activity_captured and len(facts.model_call_references)==2
        assert closure.postgres_snapshot_id==facts.postgres_snapshot_id==pg.snapshot_id
        inventory_sha=write_database_backup_inventory(tmp_path/'database-inventory.json',facts)
        closure_sha=write_backup_closure(tmp_path/'closure.json',closure)
        mysql=await asyncio.to_thread(backup_mysql_tables,mysql_source,tables,tmp_path/'mysql.sql',
            client_options=mysql_tools[2],dump_command=mysql_tools[0])
        for ref in (pg,mysql):
            assert ref.command_output.stdout==ref.command_output.stderr==b''
        redis_ref=await backup_redis_keys(redis,keys,tmp_path/'redis.zip')
        obj=await backup_database_inventory_objects(storage,facts,tmp_path/'objects.zip',bucket_name=source.storage.rustfs_bucket)
        assert obj.schema_version==2  # Maintenance v2 preserves the empty ToolArtifact bytes.
        assert len(facts.local_file_references)==1 and facts.local_file_references[0].path==str(local_path)
        local=await backup_local_files(facts.local_file_references,tmp_path/'local.zip')
        manifest=FrameworkBackupManifest(schema_version=2,manifest_id='database-'+h.prefix,
            captured_at=datetime.now(timezone.utc),postgres=pg,mysql=mysql,redis=redis_ref,
            closure=closure,closure_file='closure.json',closure_sha256=closure_sha,database_inventory=facts,
            database_inventory_file='database-inventory.json',database_inventory_sha256=inventory_sha,
            object_archive=obj,object_archive_file='objects.zip',local_file_archive=local,local_file_archive_file='local.zip')
        path=tmp_path/'manifest.json'
        write_backup_manifest(path,manifest)
        assert verify_backup_manifest(path).schema_version==2
        assert len(facts.session_ids)==2 and len(facts.runtime_bindings)==3 and len(facts.checkpoint_scopes)==5
        assert manifest.external_object_count==4
        await redis.delete(*keys)
        for uri in sample.object_contents:
            await storage.delete_object_uri(uri)
        local_path.unlink()  # Only remove this test-owned source file.
        assert await asyncio.to_thread(database_rows,target)=={}
        environment={key:value for key,value in os.environ.items()
            if key.upper().split('__')[0] not in {'DATABASE','STORAGE','DEEP_AGENTS'}}
        environment.update(DATABASE=target.database.model_dump_json(),STORAGE=source.storage.model_dump_json(),
            DEEP_AGENTS=target.deep_agents.model_dump_json())
        args=[sys.executable,'-m','src.cli.framework_backup_restore','--manifest',str(path),
            '--postgres-database',target.database.postgres_database,'--mysql-database',target.database.mysql_database,
            '--mysql-client-options',mysql_tools[2],'--redis-database',str(redis.connection_pool.connection_kwargs.get('db',0))]
        for variable,option in [('FRAMEWORK_BACKUP_POSTGRES_CONTAINER','--postgres-docker-container'),
            ('FRAMEWORK_BACKUP_MYSQL_CONTAINER','--mysql-docker-container')]:
            if os.getenv(variable): args += [option,os.environ[variable]]
        wrong_root=tmp_path/'wrong-root'
        wrong_root.mkdir()
        rejected=await asyncio.to_thread(subprocess.run,[*args,'--local-file-destination-root',str(wrong_root)],
            env=environment,capture_output=True,cwd=Path(__file__).resolve().parents[1],timeout=120)
        (tmp_path/'preflight.stdout').write_bytes(rejected.stdout)
        (tmp_path/'preflight.stderr').write_bytes(rejected.stderr)
        assert rejected.returncode!=0 and b'preflight.local_files' in rejected.stderr,(rejected.stdout,rejected.stderr)
        assert await asyncio.to_thread(database_rows,target)=={}
        assert await asyncio.to_thread(validate_mysql_restore_target,mysql_target) is None
        assert not await redis.exists(*keys) and not local_path.exists()
        for uri in sample.object_contents:
            assert await storage.read_object_uri_if_exists(uri) is None
        args += ['--local-file-destination-root',str(artifact_root)]
        result=await asyncio.to_thread(subprocess.run,args,env=environment,capture_output=True,
            cwd=Path(__file__).resolve().parents[1],timeout=120)
        (tmp_path/'restore.stdout').write_bytes(result.stdout)
        (tmp_path/'restore.stderr').write_bytes(result.stderr)
        assert result.returncode==0,(result.stdout,result.stderr)
        stages=json.loads(result.stdout)['stages']
        assert stages['objects']=={'created':4,'existing':0}
        assert stages['redis']=={'created':1,'absent':1,'expired':0}
        assert stages['local_files']=={'created':1,'existing':0}
        assert local_path.read_bytes()==local_content
        restored_jobs=ToolJobService(PostgresToolJobStore(target))
        restored_artifact=await restored_jobs.get_artifact(local_id)
        assert restored_artifact.path==str(local_path)
        app=FastAPI()
        app.include_router(router,prefix='/api/v1')
        app.state.settings=target
        app.state.session_service=build_services(target,object(),object())[2]
        app.state.tool_job_service=restored_jobs
        async with AsyncClient(transport=ASGITransport(app=app),base_url='http://test') as client:
            response=await client.get(f'/api/v1/sessions/{h.session_id}/artifacts/{local_id}/content')
        assert response.status_code==200 and response.content==local_content
        assert await asyncio.to_thread(database_rows,target)==pg_before
        assert await asyncio.to_thread(mysql_table_hashes,mysql_target,tables)==mysql_before
        assert {key:(await redis.dump(key),await redis.pexpiretime(key)) for key in keys}==original_redis
        assert {uri:(await storage.read_object_uri(uri))['content'] for uri in sample.object_contents}==sample.object_contents
        restored_facts=await capture_database_backup_inventory(target)
        # The actual database name/observation snapshot changes by design; all
        # persisted reference facts and configured source tables must match.
        assert restored_facts.schema_version==3 and facts.schema_version==4
        assert restored_facts.postgres_snapshot_id is None and facts.postgres_snapshot_id==pg.snapshot_id
        dynamic={'source_database','observed_at','database_snapshot','schema_version','postgres_snapshot_id'}
        assert restored_facts.model_dump(mode='json',exclude=dynamic)==facts.model_dump(mode='json',exclude=dynamic)
        async with restored_provider.open(source=producer) as reader:
            assert await reader.aget_tuple(sample.root)==original_checkpoint
        assert await asyncio.to_thread(database_rows,source)==pg_before
        assert await asyncio.to_thread(mysql_table_hashes,mysql_source,tables)==mysql_before
        (tmp_path/'restore-evidence.json').write_text(json.dumps({'manifest_version':2,'session_count':2,
            'source_postgres':source.database.postgres_database,'target_postgres':target.database.postgres_database,
            'source_mysql':source.database.mysql_database,'target_mysql':target.database.mysql_database,
            'binding_count':3,'checkpoint_scopes':5,'checkpoint_count':sum(len(s.checkpoint_parents) for s in facts.checkpoint_scopes),
            'postgres_tables':len(pg_before),'mysql_tables':len(tables),'original_checkpoint_equal':True,
            'inventory_persisted_facts_equal':True,'source_unchanged':True,'stages':stages,
            'local_artifact_path_equal':True,'restored_pg_download_status':response.status_code,
            'local_sha256':hashlib.sha256(response.content).hexdigest()},indent=2))
    finally:
        await restored_provider.close()
        await redis.delete(*keys)
        await redis.aclose()
        for uri in sample.object_contents:
            await storage.delete_object_uri(uri)
        await storage.close()
