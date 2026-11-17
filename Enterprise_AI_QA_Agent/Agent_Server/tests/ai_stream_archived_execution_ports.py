"""Run external acceptance fixtures with all production src in one release.

Test fixtures are intentionally outside the archive. They may supply local
providers/ports but cannot satisfy the production source inventory oracle.
"""
import hashlib
import json
import os
from pathlib import Path
import sys


def source_inventory(source, manifest):
    modules = {}
    for name, module in tuple(sys.modules.items()):
        if (name == "src" or name.startswith("src.")) and getattr(module, "__file__", None):
            path = Path(module.__file__).resolve()
            assert path.is_relative_to(source), f"Production module outside restored release: {name}"
            relative = path.relative_to(source).as_posix()
            content = path.read_bytes()
            material = manifest["files"][relative]
            assert len(content) == material["size_bytes"]
            assert hashlib.sha256(content).hexdigest() == material["sha256"]
            modules[name] = relative
    assert modules and "src.application.performance.perf_runner_service" in modules
    return modules


if __name__ == "__main__":
    source, workspace, evidence = (Path(arg).resolve() for arg in sys.argv[1:4])
    # Import src before pytest adds the external test directory to sys.path.
    # Its package path then remains in the verified archive for every import.
    sys.path[:0] = [str(source / "Agent_Server"), str(workspace), str(workspace / "tests")]
    import src
    import pytest

    assert Path(src.__file__).resolve().is_relative_to(source)
    from src.runtime.framework_release_archive import verify_release

    reference = json.loads(Path(os.environ["QA_ARCHIVED_REFERENCE"]).read_text(encoding="utf-8"))
    manifest = verify_release(Path(os.environ["QA_ARCHIVED_STORE"]), reference).model_dump(mode="json")
    class Inventory:
        def pytest_sessionfinish(self, session, exitstatus):
            modules = source_inventory(source, manifest)
            (evidence / "archived-source-inventory.json").write_text(json.dumps({
                "source_revision": manifest["source_revision"], "all_src_inside_release": True,
                "src_modules": modules, "original_exitstatus": int(exitstatus),
                "scope": "restored production src; external acceptance fixtures, installed dependencies"},
                indent=2), encoding="utf-8")
    raise SystemExit(pytest.main([str(workspace / "tests/ai_stream_archived_execution_case.py"),
        "-vv", "-rs", "--tb=short", "-W", "error::pytest.PytestUnhandledThreadExceptionWarning",
        "--basetemp=" + str(evidence / "child-temp"), "--junitxml=" + str(evidence / "child.xml"),
        "-o", "cache_dir=" + str(evidence / "child-cache")], plugins=[Inventory()]))
