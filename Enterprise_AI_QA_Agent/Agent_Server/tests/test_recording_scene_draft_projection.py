"""Actual draft projection must carry the scene meaning and its alias evidence."""
import json
import os
from pathlib import Path

from tests.recording_samples import recording_json


def test_saved_alias_has_the_recorded_locator_basis():
    path = os.getenv("SCENE_DRAFT_PROJECTION_FILE")
    data = json.loads(Path(path).read_bytes()) if path is not None else recording_json("scene_draft")
    draft = data["version"]
    alias=draft["test_data"]["scene"]["aliases"][0]
    matching=next(s for s in draft["steps"] if s["data"]["seq"]==alias["source_seq"])
    assert alias.get("target")==matching["data"]["event"]["target"]
    assert alias.get("page")==matching["data"]["event"]["page"]
