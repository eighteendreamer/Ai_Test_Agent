"""Run the unmodified official suite from the pinned PostgreSQL release source.

The optional source checkout is test input, never an installed app dependency.
Runtime owner permissions remain covered by test_framework_checkpoint_fencing.
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg import sql

from src.application.deep_agents.checkpoint_provider import DeepAgentCheckpointProvider
from src.application.deep_agents.threaded_postgres_saver import ThreadedPostgresSaver
from src.core.config import get_settings
from src.infrastructure.postgres_runtime import postgres_connect
from src.runtime.execution_context import current_framework_owner
from tests.live_postgres_config import LivePostgresTestConfig


UPSTREAM_REVISION = "fde3068970679184b68d3d068a92c83c966a4888"
SOURCE_ENV = "FRAMEWORK_SAVER_CONFORMANCE_SOURCE_ROOT"
# Official checkpointpostgres==3.1.2 source; normalize Git's CRLF checkout only.
SOURCE_SHA256 = {
    "__init__.py": "c0cc80fcb09b22f6dbfbe1f35fdeac8835edcad2e4678c613d95d63773a95abd",
    "capabilities.py": "9a854e54a8b2982616231fcf42d01eef452ed005d5a295c5d4b0d393cd119297",
    "initializer.py": "bf899ff6663e327f6b69ff257a5ae5f33743f108d24d46988afcdd7b872d1a60",
    "report.py": "b2992f33daf7f177ff441fc6adbeadca47ffcdfe33025fe78bb2f4a55a90e9a0",
    "spec/__init__.py": "3617649751c387de61ea730b4f165ce7e124b9a8c17898019d204929a80ba35b",
    "spec/_delta_fixtures.py": "088e9ab60051c1fb78b92f00d2e33725005d6de20980f7943333ea44e4f40e04",
    "spec/test_copy_thread.py": "40f255dfb3df6ebdd8f39d640f96bcf532f38d5135aa4f50b2293178c5ba0943",
    "spec/test_delete_for_runs.py": "4aa90293418b71d79701ecc7d512de96fbb00236d468dc0e7ed970032c07181d",
    "spec/test_delete_thread.py": "0fbb93d2209aa46c16f44a312117bdbd4ae4efac8a6fccc1320dd8dd52f8c422",
    "spec/test_delta_channel_history.py": "c422a6f4474a7e39e0a35843c8f63acb71fef11888e9c5c6b750e4e0f1549189",
    "spec/test_get_tuple.py": "ebb06e61a136fe6ca76b24d6c560943c98434b7f6670560f50bf84da0b0df914",
    "spec/test_list.py": "b9e31b0cef24eba5921193db4dd1c3344f62e308b136abbe673ca0e310e50a98",
    "spec/test_prune.py": "18490c97c1eaed246b634cc2754132abbd7be2af823d200916e024c9ff9853d4",
    "spec/test_put.py": "aa6c6fa71ddfd4db03a8b1f25e992fc9a7732286c879e289baebedd2e11e4286",
    "spec/test_put_writes.py": "598b9032a5b0bfe3286166d6b95ada1646746183b9c3d854d8e205a3e428b781",
    "test_utils.py": "e90fd65d8df03fc184842034b4456da91411631d8ed79fb8affdff62a9803b85",
    "validate.py": "742c2eeebb5c5d5aff198c02d47b09fe8ec070641004b69def9a397228e18551",
}
EXPECTED_CASES = {"put": 17, "put_writes": 10, "get_tuple": 10,
    "list": 16, "delete_thread": 5, "delta_channel_history": 8}
UNIMPLEMENTED_EXTENSIONS = {"delete_for_runs", "copy_thread", "prune"}


@pytest.fixture
def official_conformance(monkeypatch):
    if not LivePostgresTestConfig().run_live_postgres_tests:
        pytest.skip("RUN_LIVE_POSTGRES_TESTS is not enabled")
    selected = os.environ.get(SOURCE_ENV)
    assert selected, f"Set {SOURCE_ENV} to the official {UPSTREAM_REVISION} source checkout"
    library = Path(selected).resolve() / "libs/checkpoint-conformance"
    package = library / "langgraph/checkpoint/conformance"
    assert {p.relative_to(package).as_posix() for p in package.rglob("*.py")} == set(SOURCE_SHA256)
    for relative, digest in SOURCE_SHA256.items():
        assert hashlib.sha256((package / relative).read_bytes().replace(b"\r\n", b"\n")).hexdigest() == digest, relative
    monkeypatch.syspath_prepend(str(library))
    module = importlib.import_module("langgraph.checkpoint.conformance")
    assert Path(module.__file__).resolve() == (package / "__init__.py").resolve()
    return module


def registered_storage(official):
    @official.checkpointer_test(name="project_threaded_postgres_pinned_3_1_2")
    async def factory():
        settings = get_settings().model_copy(deep=True)
        # Fresh official suite per capability; never share its fixed thread IDs
        # across suites or grant deletion against the application's namespace.
        schema = "conform_test_" + uuid4().hex
        settings.deep_agents.checkpoint_schema = schema
        provider = DeepAgentCheckpointProvider(settings)
        assert current_framework_owner() is None
        try:
            async with provider.open() as saver:
                assert not hasattr(saver, "runtime_owner")
                yield saver
        finally:
            await provider.close()
            with postgres_connect(settings) as conn, conn.cursor() as cur:
                cur.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
    return factory


def assert_storage_contract(report):
    assert report.passed_all_base(), report.to_dict()
    assert report.passed_all(), report.to_dict()
    assert set(report.results) == set(EXPECTED_CASES) | UNIMPLEMENTED_EXTENSIONS
    for capability, count in EXPECTED_CASES.items():
        result = report.results[capability]
        assert result.detected and result.passed is True, capability
        assert (result.tests_passed, result.tests_failed, result.tests_skipped) == (count, 0, 0), capability
    for capability in UNIMPLEMENTED_EXTENSIONS:
        result = report.results[capability]
        assert not result.detected and result.passed is None, capability
        assert (result.tests_passed, result.tests_failed, result.tests_skipped) == (0, 0, 1), capability


@pytest.mark.asyncio
async def test_pinned_official_storage_contract(official_conformance, record_testsuite_property):
    report = await official_conformance.validate(registered_storage(official_conformance))
    record_testsuite_property("official_saver_revision", UPSTREAM_REVISION)
    record_testsuite_property("official_saver_conformance", json.dumps(report.to_dict()))
    assert_storage_contract(report)


@pytest.mark.asyncio
async def test_missing_delta_reader_cannot_pass_the_project_conformance_gate(
    official_conformance, monkeypatch, record_testsuite_property,
):
    from langgraph.checkpoint.base import BaseCheckpointSaver

    # A real negative control: the official detector now sees no Delta reader.
    # Its aggregate label still says FULL for the remaining supported methods.
    monkeypatch.setattr(ThreadedPostgresSaver, "aget_delta_channel_history", BaseCheckpointSaver.aget_delta_channel_history)
    report = await official_conformance.validate(registered_storage(official_conformance))
    assert report.passed_all_base() and report.passed_all()
    assert report.results["delta_channel_history"].detected is False
    record_testsuite_property("missing_delta_negative_control", json.dumps(report.to_dict()))
    with pytest.raises(AssertionError, match="delta_channel_history"):
        assert_storage_contract(report)
