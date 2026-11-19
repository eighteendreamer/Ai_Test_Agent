"""One PostgreSQL exporter owns the inventory and native dump read point."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

from psycopg import sql
import pytest

from src.infrastructure.postgres_runtime import postgres_connect
from tests.test_agent_task_dispatch import harness
from tests.test_framework_checkpoint_fencing import checkpoint_harness
from tests.test_framework_consistent_backup import model_reference_harness
from tests.test_framework_database_backup_inventory import inventory_harness
from tests.test_framework_postgres_backup import backup_databases,postgres_commands,database_rows


@pytest.mark.asyncio
async def test_inventory_and_dump_use_same_exported_snapshot_despite_mid_capture_commit(
    inventory_harness,backup_databases,postgres_commands,tmp_path,monkeypatch,
):
    from src.runtime import framework_database_backup_inventory as inventory
    from src.runtime.framework_postgres_backup import restore_postgres_database

    h=inventory_harness.h
    source=h.settings
    before=await asyncio.to_thread(database_rows,source)
    original=inventory._model_evidence_objects
    observed=[]
    committed=False

    def commit_after_export(cur,*args):
        nonlocal committed
        cur.execute("SELECT pg_backend_pid() AS pid,current_setting('transaction_read_only') AS read_only")
        observed.append(dict(cur.fetchone()))
        if not committed:
            with postgres_connect(source) as conn,conn.cursor() as writer:
                writer.execute(sql.SQL("INSERT INTO {} VALUES ('after-export',%s,'inline://after-export','inline_text','new body')")
                    .format(sql.Identifier(source.database.postgres_tool_artifact_table)),(h.session_id,))
            committed=True
        return original(cur,*args)

    monkeypatch.setattr(inventory,'_model_evidence_objects',commit_after_export)
    pg,facts=await asyncio.to_thread(inventory.backup_postgres_database_with_inventory,
        source,tmp_path/'paired.dump',dump_command=postgres_commands[0])
    assert committed and len({item['pid'] for item in observed})==1
    assert all(item['read_only']=='on' for item in observed)
    assert facts.schema_version==6 and facts.postgres_snapshot_id==pg.snapshot_id
    assert facts.model_call_activity_captured and len(facts.model_call_references)==2
    assert {item.artifact_id for item in facts.tool_artifact_references}=={'artifact-first','artifact-second'}
    target=source.model_copy(deep=True)
    target.database.postgres_database=backup_databases.target_name
    result=await asyncio.to_thread(restore_postgres_database,target,tmp_path/'paired.dump',pg,
        restore_command=postgres_commands[1])
    assert result.stdout==result.stderr==pg.command_output.stdout==pg.command_output.stderr==b''
    assert await asyncio.to_thread(database_rows,target)==before
    assert await asyncio.to_thread(database_rows,source)!=before
    live=await inventory.capture_database_backup_inventory(source)
    assert {item.artifact_id for item in live.tool_artifact_references}=={'artifact-first','artifact-second','after-export'}
    restored=await inventory.capture_database_backup_inventory(target)
    assert {item.artifact_id for item in restored.tool_artifact_references}=={'artifact-first','artifact-second'}


@pytest.mark.asyncio
async def test_paired_dump_cli_publishes_matching_snapshot_metadata(
    inventory_harness,backup_databases,postgres_commands,tmp_path,
):
    from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory
    from src.runtime.framework_postgres_backup import PostgresBackupReference

    settings=inventory_harness.h.settings
    output,archive,reference=(tmp_path/name for name in ('inventory.json','paired.dump','postgres-reference.json'))
    env={key:value for key,value in os.environ.items() if key.upper().split('__')[0] not in {'DATABASE','DEEP_AGENTS'}}
    env.update(DATABASE=settings.database.model_dump_json(),DEEP_AGENTS=settings.deep_agents.model_dump_json())
    args=[sys.executable,'-m','src.cli.framework_database_backup_inventory','--postgres-database',settings.database.postgres_database,
        '--output',str(output),'--postgres-archive',str(archive),'--postgres-reference',str(reference)]
    if os.getenv('FRAMEWORK_BACKUP_POSTGRES_CONTAINER'):
        args += ['--postgres-docker-container',os.environ['FRAMEWORK_BACKUP_POSTGRES_CONTAINER']]
    result=await asyncio.to_thread(subprocess.run,args,env=env,capture_output=True,
        cwd=Path(__file__).resolve().parents[1],timeout=120)
    (tmp_path/'paired.stdout').write_bytes(result.stdout)
    (tmp_path/'paired.stderr').write_bytes(result.stderr)
    assert result.returncode==0,(result.stdout,result.stderr)
    facts=FrameworkDatabaseBackupInventory.model_validate_json(output.read_bytes())
    pg=PostgresBackupReference.model_validate_json(reference.read_bytes())
    assert facts.schema_version==6 and facts.postgres_snapshot_id==pg.snapshot_id
    assert facts.model_call_activity_captured and len(facts.model_call_references)==2
    assert pg.archive_sha256==hashlib.sha256(archive.read_bytes()).hexdigest()
    assert json.loads(result.stdout)['inventory_sha256']==hashlib.sha256(output.read_bytes()).hexdigest()
    assert b'rustfs://' not in result.stdout+result.stderr


@pytest.mark.asyncio
async def test_failed_snapshot_inventory_reader_never_runs_or_publishes_dump(
    inventory_harness,backup_databases,postgres_commands,tmp_path,monkeypatch,
):
    from src.runtime import framework_database_backup_inventory as inventory
    from src.runtime import framework_postgres_backup as postgres

    failure=RuntimeError('controlled-read-failure')
    def reject(*args,**options):
        assert options=={"runner_state_paths":(),"runner_journal_paths":(),"runner_local_roots":()}
        raise failure
    monkeypatch.setattr(inventory,'_read_database_backup_inventory',reject)
    monkeypatch.setattr(postgres,'_run',lambda *args,**kwargs:pytest.fail('Failed reader must precede pg_dump'))
    with pytest.raises(RuntimeError) as caught:
        await asyncio.to_thread(inventory.backup_postgres_database_with_inventory,
            inventory_harness.h.settings,tmp_path/'failed.dump',dump_command=postgres_commands[0])
    assert caught.value is failure
    assert not (tmp_path/'failed.dump').exists() and not list(tmp_path.glob('.postgres-backup-*'))


@pytest.mark.asyncio
async def test_closure_inventory_and_dump_share_snapshot_across_mid_reader_commit(
    inventory_harness,backup_databases,postgres_commands,tmp_path,monkeypatch,
):
    from src.runtime import framework_consistent_backup as closure_module
    from src.runtime import framework_database_backup_inventory as inventory
    from src.runtime.framework_postgres_backup import restore_postgres_database
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    sample=inventory_harness
    h=sample.h
    source=RuntimeCheckpointSource.model_validate(h.owner.runtime_owner.model_dump(exclude={'owner_token'}))
    before=await asyncio.to_thread(database_rows,h.settings)
    read_inventory=inventory._read_database_backup_inventory
    read_artifacts=closure_module._tool_artifact_references
    observations=[]

    def observe(cur):
        cur.execute("SELECT pg_backend_pid() AS pid,current_setting('transaction_read_only') AS read_only")
        observations.append(dict(cur.fetchone()))

    def commit_between_readers(settings,cur,**options):
        facts=read_inventory(settings,cur,**options)
        observe(cur)
        with postgres_connect(settings) as conn,conn.cursor() as writer:
            writer.execute(sql.SQL("INSERT INTO {} VALUES ('between-readers',%s,'inline://new','inline_text','new')")
                .format(sql.Identifier(settings.database.postgres_tool_artifact_table)),(h.session_id,))
        return facts

    def observe_closure(cur,*args):
        observe(cur)
        return read_artifacts(cur,*args)

    monkeypatch.setattr(inventory,'_read_database_backup_inventory',commit_between_readers)
    monkeypatch.setattr(closure_module,'_tool_artifact_references',observe_closure)
    pg,facts,closure=await asyncio.to_thread(inventory.backup_postgres_recovery_point,h.settings,tmp_path/'point.dump',
        source=source,checkpoint_config=sample.root,dump_command=postgres_commands[0])
    assert len(observations)==2 and len({row['pid'] for row in observations})==1
    assert all(row['read_only']=='on' for row in observations)
    assert closure.schema_version==5 and facts.schema_version==6
    assert facts.model_call_activity_captured and len(facts.model_call_references)==2
    assert closure.postgres_snapshot_id==facts.postgres_snapshot_id==pg.snapshot_id
    assert closure.application_identities['tool_artifact']==('artifact-first',)
    assert {row.artifact_id for row in facts.tool_artifact_references}=={'artifact-first','artifact-second'}
    target=h.settings.model_copy(deep=True)
    target.database.postgres_database=backup_databases.target_name
    await asyncio.to_thread(restore_postgres_database,target,tmp_path/'point.dump',pg,restore_command=postgres_commands[1])
    assert await asyncio.to_thread(database_rows,target)==before
    live=await closure_module.capture_backup_closure(h.settings,source=source,checkpoint_config=sample.root)
    assert live.schema_version==4 and live.postgres_snapshot_id is None
    assert live.application_identities['tool_artifact']==('artifact-first','between-readers')
    restored=await closure_module.capture_backup_closure(target,source=source,checkpoint_config=sample.root)
    assert restored.application_identities['tool_artifact']==closure.application_identities['tool_artifact']


@pytest.mark.asyncio
async def test_recovery_point_closure_failure_precedes_native_dump(
    inventory_harness,backup_databases,tmp_path,monkeypatch,caplog,
):
    from src.runtime import framework_consistent_backup as closure_module
    from src.runtime import framework_database_backup_inventory as inventory
    from src.runtime import framework_postgres_backup as postgres
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    failure=RuntimeError('controlled-closure-read-failure')
    def reject(*args):
        raise failure
    monkeypatch.setattr(closure_module,'_read_backup_closure',reject)
    monkeypatch.setattr(postgres,'_run',lambda *args,**kwargs:pytest.fail('Closure failure must precede native dump'))
    sample=inventory_harness
    source=RuntimeCheckpointSource.model_validate(sample.h.owner.runtime_owner.model_dump(exclude={'owner_token'}))
    with pytest.raises(RuntimeError) as caught:
        await asyncio.to_thread(inventory.backup_postgres_recovery_point,sample.h.settings,tmp_path/'failed-point.dump',
            source=source,checkpoint_config=sample.root)
    assert caught.value is failure
    records=[row for row in caplog.records if row.getMessage()=='framework_postgres_inventory_pair_failed']
    assert len(records)==1 and records[0].recovery_phase=='closure'
    assert not (tmp_path/'failed-point.dump').exists() and not list(tmp_path.glob('.postgres-backup-*'))


@pytest.mark.asyncio
async def test_recovery_point_cli_publishes_closure_with_matching_exported_snapshot(
    inventory_harness,backup_databases,postgres_commands,tmp_path,
):
    from src.runtime.framework_consistent_backup import FrameworkBackupClosure
    from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory
    from src.runtime.framework_postgres_backup import PostgresBackupReference
    from src.schemas.runtime_binding import RuntimeCheckpointSource

    sample=inventory_harness
    settings=sample.h.settings
    source=RuntimeCheckpointSource.model_validate(sample.h.owner.runtime_owner.model_dump(exclude={'owner_token'}))
    (tmp_path/'source.json').write_text(source.model_dump_json(),encoding='utf-8')
    (tmp_path/'checkpoint.json').write_text(json.dumps(sample.root),encoding='utf-8')
    env={key:value for key,value in os.environ.items() if key.upper().split('__')[0] not in {'DATABASE','DEEP_AGENTS'}}
    env.update(DATABASE=settings.database.model_dump_json(),DEEP_AGENTS=settings.deep_agents.model_dump_json())
    args=[sys.executable,'-m','src.cli.framework_database_backup_inventory','--postgres-database',settings.database.postgres_database,
        '--output',str(tmp_path/'inventory.json'),'--postgres-archive',str(tmp_path/'point.dump'),
        '--postgres-reference',str(tmp_path/'postgres-reference.json'),'--checkpoint-source',str(tmp_path/'source.json'),
        '--checkpoint-config',str(tmp_path/'checkpoint.json'),'--closure-output',str(tmp_path/'closure.json')]
    if os.getenv('FRAMEWORK_BACKUP_POSTGRES_CONTAINER'):
        args+=['--postgres-docker-container',os.environ['FRAMEWORK_BACKUP_POSTGRES_CONTAINER']]
    result=await asyncio.to_thread(subprocess.run,args,env=env,capture_output=True,
        cwd=Path(__file__).resolve().parents[1],timeout=120)
    (tmp_path/'point.stdout').write_bytes(result.stdout)
    (tmp_path/'point.stderr').write_bytes(result.stderr)
    assert result.returncode==0,(result.stdout,result.stderr)
    facts=FrameworkDatabaseBackupInventory.model_validate_json((tmp_path/'inventory.json').read_bytes())
    closure=FrameworkBackupClosure.model_validate_json((tmp_path/'closure.json').read_bytes())
    pg=PostgresBackupReference.model_validate_json((tmp_path/'postgres-reference.json').read_bytes())
    assert closure.schema_version==5 and closure.postgres_snapshot_id==facts.postgres_snapshot_id==pg.snapshot_id
    assert json.loads(result.stdout)['closure_sha256']==hashlib.sha256((tmp_path/'closure.json').read_bytes()).hexdigest()
    assert b'owner_token' not in result.stdout+result.stderr and b'rustfs://' not in result.stdout+result.stderr


@pytest.mark.asyncio
async def test_failed_paired_dump_preserves_native_streams_and_never_returns_a_pair(
    inventory_harness,backup_databases,tmp_path,
):
    from src.runtime.framework_database_backup_inventory import backup_postgres_database_with_inventory
    from src.runtime.framework_postgres_backup import PostgresBackupProcessError

    command=(sys.executable,'-c',"import sys; sys.stdout.buffer.write(b'partial-private-dump'); "
        "sys.stderr.buffer.write(b'private-native-failure'); sys.exit(23)")
    with pytest.raises(PostgresBackupProcessError) as caught:
        await asyncio.to_thread(backup_postgres_database_with_inventory,inventory_harness.h.settings,
            tmp_path/'failed.dump',dump_command=command)
    assert caught.value.returncode==23
    assert caught.value.stdout==b'partial-private-dump' and caught.value.stderr==b'private-native-failure'
    assert not (tmp_path/'failed.dump').exists() and not list(tmp_path.glob('.postgres-backup-*'))
