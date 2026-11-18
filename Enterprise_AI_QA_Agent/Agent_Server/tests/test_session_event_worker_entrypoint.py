"""The real SSE child must not cold-import its entire pytest/SDK fixture graph."""
from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from tests.test_session_event_delivery import _worker_publish_events


def test_session_event_worker_cold_import_excludes_parent_test_and_runtime_services():
    # f536-sse-diagnostic measured 10.387s importing the original test module,
    # within an unchanged 15s event-delivery deadline. Verify the import
    # boundary rather than introducing a timing threshold or retry.
    script = """
import importlib,json,sys
sys.path.insert(0,sys.argv[1])
importlib.import_module(sys.argv[2])
heavy=('pytest','test_session_event_delivery','tests.test_session_event_delivery',
    'src.application.runtime.runtime_service','src.application.sessions.session_service')
print(json.dumps({'heavy_modules':[name for name in heavy if name in sys.modules]}))
"""
    result = subprocess.run([sys.executable, "-I", "-B", "-c", script,
        str(Path(__file__).resolve().parents[1]), _worker_publish_events.__module__],
        capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout)["heavy_modules"] == []
