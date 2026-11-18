"""The live CLI harness must actually select its Python and source checkout."""
import json
from pathlib import Path
import sys
import venv

import pytest

from src.core.config import get_settings
from tests.test_execution_worker_cli import Processes, SERVER_ROOT, child_environment


PROBE = """import json, os, pathlib, src, sys
print(json.dumps({'prefix': sys.prefix, 'cwd': os.getcwd(),
    'source': str(pathlib.Path(src.__file__).resolve())}))
"""


@pytest.mark.asyncio
async def test_selected_python_and_source_survive_settings_environment_refresh(tmp_path):
    prefix = tmp_path / "venv"
    venv.EnvBuilder(with_pip=False).create(prefix)
    python = prefix / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")
    source = tmp_path / "release"
    (source / "src").mkdir(parents=True)
    (source / "src" / "__init__.py").write_text("", encoding="utf-8")
    settings = get_settings()
    processes = Processes(tmp_path, settings, python=python, source_root=source)
    # The original main/CLI tests refresh this after changing their Settings.
    processes.env = child_environment(settings)
    try:
        child = processes.start("selected", "-c", PROBE)
        assert await processes.wait(child) == 0
    finally:
        await processes.close()
    result = json.loads((tmp_path / "selected.stdout").read_text(encoding="utf-8"))
    assert Path(result["prefix"]).resolve() == prefix.resolve()
    assert Path(result["cwd"]).resolve() == source.resolve()
    assert Path(result["source"]) == (source / "src" / "__init__.py").resolve()
    assert (tmp_path / "selected.stderr").read_bytes() == b""


@pytest.mark.asyncio
async def test_default_processes_keep_original_python_and_checkout(tmp_path):
    processes = Processes(tmp_path, get_settings())
    try:
        child = processes.start("original", "-c", PROBE)
        assert await processes.wait(child) == 0
    finally:
        await processes.close()
    result = json.loads((tmp_path / "original.stdout").read_text(encoding="utf-8"))
    assert Path(result["prefix"]).resolve() == Path(sys.prefix).resolve()
    assert Path(result["cwd"]).resolve() == SERVER_ROOT
    assert Path(result["source"]) == (SERVER_ROOT / "src" / "__init__.py").resolve()
    assert (tmp_path / "original.stderr").read_bytes() == b""
