"""Independent immutable releases use real restricted object credentials."""
from __future__ import annotations

from contextlib import asynccontextmanager
import hashlib
import json
import os
from pathlib import Path
import tempfile

from botocore.exceptions import ClientError
import pytest

from src.runtime.framework_release_archive import FrameworkReleaseReference
from tests.test_ai_stream_production_cli import (
    test_reviewed_sdk_load_uses_real_main_cli_and_original_history_action as run_sdk_main,
)
from tests.test_execution_worker_cli import child_environment, isolated_runtime
from tests.test_framework_independent_install import run_independent_installs
from tests.test_framework_installed_approval import ReleaseProcesses, build_installed_release_pair
from tests.test_rustfs_scoped_runtime import error_code, scoped_storage


pytestmark=pytest.mark.skipif(any(os.getenv(name)!="1" for name in (
    "RUN_OFFLINE_RELEASE_INSTALL","RUN_LIVE_EXECUTION_CLI_TESTS","RUN_LIVE_RUSTFS_TESTS")),
    reason="requires original hash-locked wheelhouse, independent installs and authorized local services")


@pytest.fixture(scope="module")
def scoped_installed_releases(tmp_path_factory):
    evidence=tmp_path_factory.mktemp("scoped-installed-sdk")
    with tempfile.TemporaryDirectory(prefix="qa-scoped-sdk-") as directory:
        root=Path(directory).resolve()
        assert root.parent==Path(tempfile.gettempdir()).resolve() and root.name.startswith("qa-scoped-sdk-")
        run_independent_installs(evidence,root)
        material=json.loads((evidence/"independent-install-result.json").read_bytes())
        prefixes=[root/name for name in ("producer","consumer")]
        pythons=[prefix/("Scripts/python.exe" if os.name=="nt" else "bin/python") for prefix in prefixes]
        yield evidence,material,pythons,prefixes
        # TemporaryDirectory removes only the two prefixes this fixture made.
        assert root.parent==Path(tempfile.gettempdir()).resolve() and root.name.startswith("qa-scoped-sdk-")


@pytest.mark.asyncio
@pytest.mark.parametrize("decision",["approved","denied"])
async def test_independent_sdk_main_and_worker_preserve_original_objects_under_scoped_sts(
    tmp_path,scoped_installed_releases,decision):
    evidence,material,pythons,prefixes=scoped_installed_releases
    store,references,sources=await build_installed_release_pair(tmp_path,scoped_installed_releases)
    reference,source=references[1],sources[1]
    uuid_pattern="????????-????-????-????-????????????"
    patterns=("framework-models/*",f"{uuid_pattern}/{uuid_pattern}/performance-test-runner/*")
    async with scoped_storage(tmp_path,object_patterns=patterns) as (service,admin,bucket):
        storage=service._settings.storage
        credentials=(storage.rustfs_access_key,storage.rustfs_secret_key,storage.rustfs_session_token)
        verified={}

        def process_factory(directory,settings):
            return ReleaseProcesses(directory,settings,python=pythons[1],
                source=source,store=store,reference=reference)

        @asynccontextmanager
        async def runtime(directory):
            async with isolated_runtime(directory,processes_factory=process_factory) as resources:
                settings,processes,_,_,_=resources
                settings.storage=storage.model_copy(update={
                    "artifact_root_dir":settings.storage.artifact_root_dir})
                processes.env=child_environment(settings)
                yield resources
                result=json.loads((tmp_path/"sdk-main-result.json").read_bytes())
                ledger=result["ledger"]
                for call in ledger:
                    objects=[call["request"],
                        *[entry["response"] for entry in call["response_observations"]],
                        *[obj for wire in call["wire_observations"] for obj in (wire["request"],wire["response"])]]
                    for obj in objects:
                        assert obj is not None
                        uri=obj["storage_uri"]
                        assert uri.startswith("rustfs://"+bucket+"/framework-models/")
                        raw=(await service.read_object_uri(uri))["content"]
                        assert len(raw)==obj["size_bytes"] and hashlib.sha256(raw).hexdigest()==obj["sha256"]
                        verified[uri]={"sha256":obj["sha256"],"size_bytes":obj["size_bytes"]}
                for obj in result["job"]["output_payload"].get("artifacts",[]):
                    uri=str(obj.get("path") or "")
                    if uri.startswith("rustfs://"):
                        assert uri.startswith("rustfs://"+bucket+"/"+result["binding"]["session_id"]+"/")
                        raw=(await service.read_object_uri(uri))["content"]
                        assert len(raw)==obj["size_bytes"] and hashlib.sha256(raw).hexdigest()==obj["sha256"]
                        verified[uri]={"sha256":obj["sha256"],"size_bytes":obj["size_bytes"]}
                assert verified

        await run_sdk_main(tmp_path,(store,source,FrameworkReleaseReference.model_validate(reference)),
            decision,"openai_chat_completions",runtime_factory=runtime)
        proofs={path.name:json.loads(path.read_bytes()) for path in tmp_path.glob("*.release.json")}
        assert set(proofs)=={name+".release.json" for name in (
            "sdk-main-api","sdk-run-admission","sdk-v2-0","sdk-v2-1",
            "sdk-run-terminal-ack","sdk-v2-terminal-duplicate")}
        for proof in proofs.values():
            assert proof["release_reference"]==reference
            assert proof["prefix"]==str(prefixes[1]) and proof["source_root"]==str(source)
            assert proof["dependency_count"]==len(material["observations"][1]["dependencies"])
            assert proof["src_module_count"]>100 and proof["anthropic_config_empty"]
            assert proof["phase"]==("imports_checked" if proof["module"]=="uvicorn" else "returned")
        with pytest.raises(ClientError) as denied:
            service._rustfs_client().put_object(Bucket=bucket,Key="foreign/disallowed.json",Body=b"denied")
        assert error_code(denied.value)[1]==403
        result=json.loads((tmp_path/"sdk-main-result.json").read_bytes())
        assert result["provider_requests"]==(6 if decision=="approved" else 3)
        assert result["job"]["status"]==("completed" if decision=="approved" else "denied")
        (tmp_path/"scoped-installed-sdk-result.json").write_text(json.dumps({
            "installation_evidence":str(evidence),"source":reference,"decision":decision,
            "processes":proofs,"verified_objects":verified,"foreign_put_denied":True,
            "local_controlled_provider":True,"postgres_mysql_maintenance_credentials":True,
            "production_routing_changed":False,"credentials_persisted":False},indent=2),encoding="utf-8")
        for path in tmp_path.rglob("*"):
            if path.is_file():
                content=path.read_bytes()
                assert not any(value.encode() in content for value in credentials),(
                    "Temporary object credentials appeared in persisted evidence",path.name)
