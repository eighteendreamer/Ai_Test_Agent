"""The exact installed maintenance artifact captures original approval facts."""
from __future__ import annotations

from datetime import datetime
import hashlib
import json
import os
import zipfile

import pytest

from src.runtime.framework_consistent_backup import FrameworkBackupClosure
from src.runtime.framework_database_backup_inventory import FrameworkDatabaseBackupInventory
from src.runtime.framework_postgres_backup import PostgresBackupReference
from tests.test_framework_installed_approval import database_originals
from tests.test_framework_installed_manifest import (
    test_independent_manifest_restore_continues_original_pending_approval as run_manifest,
)
from tests.test_framework_mysql_backup import mysql_tools
from tests.test_framework_postgres_backup import backup_cli_options, postgres_commands
from tests.test_rustfs_installed_sdk import scoped_installed_releases


pytestmark=pytest.mark.skipif(any(os.getenv(name)!="1" for name in (
    "RUN_OFFLINE_RELEASE_INSTALL","RUN_LIVE_EXECUTION_CLI_TESTS",
    "RUN_LIVE_RUSTFS_TESTS","RUN_LIVE_MYSQL_BACKUP_TESTS")),
    reason="requires original fixed wheels, independent releases and authorized four-store restore")


@pytest.mark.asyncio
async def test_exact_installed_maintenance_observes_and_retains_pending_then_applied_approval(
        tmp_path,scoped_installed_releases,postgres_commands,mysql_tools,include_work=False):
    observations={}
    work_options = ("--include-work-activity",) if include_work else ()

    async def command(settings,processes,label,*args,events=("framework_database_backup_inventory_captured",)):
        child=processes.start(label,"-m","src.cli.framework_database_backup_inventory",
            "--postgres-database",settings.database.postgres_database,*work_options,*args)
        assert await processes.wait(child,timeout=120)==0
        stdout=(tmp_path/(label+".stdout")).read_bytes()
        stderr=(tmp_path/(label+".stderr")).read_text(encoding="utf-8")
        assert "framework_postgres_backup_command_diagnostic" not in stderr
        assert "framework_database_backup_inventory_published" in stderr
        assert all(event in stderr for event in events)
        return json.loads(stdout)

    async def observe(settings,processes,phase):
        path=tmp_path/("installed-"+phase+"-inventory.json")
        before=database_originals(settings)
        summary=await command(settings,processes,"maintenance-"+phase+"-observe","--output",str(path))
        facts=FrameworkDatabaseBackupInventory.model_validate_json(path.read_bytes())
        assert summary["inventory_schema_version"]==facts.schema_version==(7 if include_work else 5)
        assert summary["inventory_sha256"]==hashlib.sha256(path.read_bytes()).hexdigest()
        assert summary["approval_application_captured"] and facts.approval_application_captured
        assert facts.model_call_activity_captured and facts.runtime_bindings
        approval,=facts.approval_references
        assert approval.journal_application_captured
        if include_work:
            jobs = before["public." + settings.database.postgres_tool_job_table]
            tasks = before["public." + settings.database.postgres_agent_task_table]
            assert summary["tool_job_activity_captured"] and summary["tool_job_reference_count"] == len(jobs)
            assert {item.tool_job_id: item.status for item in facts.tool_job_references} == {
                row["id"]: row["status"] for row in jobs}
            assert {item.task_id for item in facts.unbound_task_references} == {
                row["id"] for row in tasks if row["runtime_binding"] is None}
            original, = [row for row in before["public." + settings.database.postgres_approval_table]
                if row["id"] == approval.approval_id]
            linked, = [item for item in facts.tool_job_references if approval.approval_id in item.approval_ids]
            assert linked.tool_job_id == original["metadata"]["tool_job_id"]
            assert linked.session_id == approval.session_id
            assert linked.status == ("waiting_approval" if phase == "pending" else "completed")
            if phase == "pending":
                observations["waiting_job_id"] = linked.tool_job_id
            else:
                assert observations["waiting_job_id"] == linked.tool_job_id
        assert before==database_originals(settings)
        observations[phase]={"summary":summary,"facts":facts.model_dump(mode="json")}
        return facts

    async def capture(settings,processes,directory,source,config):
        pending=await observe(settings,processes,"pending")
        approval,=pending.approval_references
        assert approval.status=="pending" and approval.journal_state is None
        assert approval.journal_applied_at is None
        source_file,config_file=directory/"maintenance-source.json",directory/"maintenance-config.json"
        source_file.write_text(source.model_dump_json(indent=2),encoding="utf-8")
        config_file.write_text(json.dumps(config,indent=2),encoding="utf-8")
        args=["--output",str(directory/"database-inventory.json"),
            "--postgres-archive",str(directory/"postgres.dump"),
            "--postgres-reference",str(directory/"maintenance-postgres-reference.json"),
            "--checkpoint-source",str(source_file),"--checkpoint-config",str(config_file),
            "--closure-output",str(directory/"closure.json")]
        args += backup_cli_options("inventory")
        before=database_originals(settings)
        summary=await command(settings,processes,"maintenance-pending-paired",*args,
            events=("framework_postgres_inventory_pair_captured","framework_backup_closure_published"))
        facts=FrameworkDatabaseBackupInventory.model_validate_json((directory/"database-inventory.json").read_bytes())
        pg=PostgresBackupReference.model_validate_json((directory/"maintenance-postgres-reference.json").read_bytes())
        closure=FrameworkBackupClosure.model_validate_json((directory/"closure.json").read_bytes())
        assert summary["inventory_schema_version"]==facts.schema_version==(8 if include_work else 6)
        assert summary["inventory_sha256"]==hashlib.sha256((directory/"database-inventory.json").read_bytes()).hexdigest()
        assert summary["closure_sha256"]==hashlib.sha256((directory/"closure.json").read_bytes()).hexdigest()
        assert facts.postgres_snapshot_id==closure.postgres_snapshot_id==pg.snapshot_id
        assert pg.archive_sha256==hashlib.sha256((directory/"postgres.dump").read_bytes()).hexdigest()
        dynamic={"schema_version","postgres_snapshot_id","observed_at","database_snapshot"}
        assert facts.model_dump(mode="json",exclude=dynamic)==pending.model_dump(mode="json",exclude=dynamic)
        assert before==database_originals(settings)
        observations["paired"]={"summary":summary,"snapshot_id":pg.snapshot_id}
        return pg,facts,closure

    async def completed(settings,processes):
        facts=await observe(settings,processes,"completed")
        approval,=facts.approval_references
        assert approval.status=="approved" and approval.journal_state=="delivered"
        assert approval.journal_applied_at is not None
        original=database_originals(settings)
        receipts,=[rows for name,rows in original.items() if name.endswith("_decision")]
        receipt,=receipts
        assert receipt["approval_id"]==approval.approval_id and receipt["state"]=="delivered"
        assert datetime.fromisoformat(receipt["applied_at"])==approval.journal_applied_at
        assert "application" in receipt["proof"]
        detail=json.loads((tmp_path/"sdk-main-result.json").read_bytes())
        assert detail["run"]["items"][0]["status"]=="passed" and len(detail["native_messages"])==4
        assert len(facts.model_call_references)==5 and all(value.phase=="completed" for value in facts.model_call_references)

    names=("maintenance-pending-observe","maintenance-pending-paired","maintenance-completed-observe")
    await run_manifest(tmp_path,scoped_installed_releases,postgres_commands,mysql_tools,"approved","retention",
        submission_deadline_seconds=900,capture_recovery_point=capture,after_main_probe=completed,
        extra_process_names=names)
    installed=json.loads((tmp_path/"installed-manifest-result.json").read_bytes())
    restored=json.loads((tmp_path/"manifest-restore-evidence.json").read_bytes())
    assert restored["redis_trial_state"] == {"source_sessions": 2, "all_sessions": 3, "removed": 5}
    namespace="qa:test:lease:"+restored["source_database"].removeprefix("up_execution_cli_")
    with zipfile.ZipFile(tmp_path/"redis.zip") as archive:
        present={row["key"] for row in json.loads(archive.read("manifest.json"))["keys"] if row["sha256"]}
    assert {f"qa:session:{sid}:events" for sid in observations["pending"]["facts"]["session_ids"]} <= present
    assert {namespace+":quota:limits", namespace+":fencing:agent"} <= present
    gate=json.loads((tmp_path/"strict-gate-result.json").read_bytes())
    assert gate["retention"]["schema_version"]==(4 if include_work else 3) and gate["retention"]["approval_application_captured"]
    assert gate["retention"]["status"]=="complete" and len(gate["retention"]["preservation_approval_ids"])==1
    if include_work:
        assert gate["retention"]["tool_job_activity_captured"]
        assert observations["waiting_job_id"] in gate["retention"]["preservation_tool_job_ids"]
        assert restored["retention"]["preservation_tool_job_ids"] == gate["retention"]["preservation_tool_job_ids"]
    assert gate["strict_deployment_accepted"] and len(installed["processes"])==18
    for name in names:
        proof=installed["processes"][name+".release.json"]
        assert proof["release_reference"]==installed["reference"]
        assert proof["source_root"]==str(tmp_path/"recovered-source") and proof["phase"]=="returned"
        assert proof["src_module_count"]>100
    (tmp_path/"installed-application-inventory-result.json").write_text(json.dumps({
        "reference":installed["reference"],"observations":observations,
        "independent_process_count":18,"restored_pending_approval_retained":True,
        "strict_retention_report_version":gate["retention"]["schema_version"],"controlled_loopback_provider":True,
        "production_wide_retirement_proven":False},indent=2),encoding="utf-8")


@pytest.mark.asyncio
async def test_installed_work_inventory_retains_original_job_across_four_store_restore(
        tmp_path, scoped_installed_releases, postgres_commands, mysql_tools):
    await test_exact_installed_maintenance_observes_and_retains_pending_then_applied_approval(
        tmp_path, scoped_installed_releases, postgres_commands, mysql_tools, include_work=True)
