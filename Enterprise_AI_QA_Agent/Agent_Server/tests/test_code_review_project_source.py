from __future__ import annotations

import pytest
from pydantic import ValidationError

from src.modes.code_review_mode.models import ProjectSource
from src.modes.code_review_mode.project_source import normalize_project_source
from src.registry.tools import ToolRegistry


@pytest.mark.parametrize(
    "arguments",
    [
        {
            "project_source": {
                "source_type": "ssh",
                "root_path": "/srv/repo",
                "ssh": {"host": "review.example.invalid", "port": 0},
            },
            "ssh_port": 2222,
        },
        {
            "source_type": "ssh",
            "root_path": "/srv/repo",
            "ssh_host": "review.example.invalid",
            "ssh_port": 0,
        },
        {
            "source_type": "ssh",
            "root_path": "/srv/repo",
            "ssh_host": "review.example.invalid",
            "ssh_port": -1,
        },
        {
            "project_source": {
                "source_type": "ssh",
                "root_path": "/srv/repo",
                "ssh": {"host": "review.example.invalid", "port": 65536},
            },
        },
    ],
    ids=["nested-zero", "alias-zero", "alias-negative", "nested-too-large"],
)
def test_ssh_project_source_rejects_invalid_explicit_ports(arguments):
    with pytest.raises(ValidationError, match="port"):
        normalize_project_source(arguments)


@pytest.mark.parametrize("port", [1, 22, 65535])
def test_ssh_project_source_accepts_valid_ports(port):
    source = normalize_project_source({
        "project_source": {
            "source_type": "ssh",
            "root_path": "/srv/repo",
            "ssh": {"host": "review.example.invalid", "port": port},
        },
    })

    assert source.ssh.port == port


@pytest.mark.parametrize(
    "arguments,expected_port",
    [
        ({"source_type": "ssh", "ssh_host": "review.example.invalid"}, 22),
        (
            {
                "project_source": {
                    "source_type": "ssh",
                    "ssh": {"host": "review.example.invalid", "port": None},
                },
                "ssh_port": 2222,
            },
            2222,
        ),
    ],
    ids=["missing-port-default", "nested-none-uses-top-level-alias"],
)
def test_ssh_project_source_defaults_only_when_port_is_missing(arguments, expected_port):
    assert normalize_project_source(arguments).ssh.port == expected_port


@pytest.mark.parametrize("port", [0, -1, 65536])
def test_project_source_model_rejects_invalid_ssh_ports(port):
    with pytest.raises(ValidationError, match="port"):
        ProjectSource(source_type="ssh", root_path="/srv/repo", ssh={
            "host": "review.example.invalid",
            "port": port,
        })


@pytest.mark.parametrize(
    "tool_key",
    [
        "project-source-loader",
        "project-tree-scanner",
        "project-file-reader",
        "project-diff-reader",
        "code-governance-runner",
        "code-review-orchestrator",
    ],
)
def test_code_review_source_schemas_publish_ssh_port_bounds(tool_key):
    schema = ToolRegistry().get(tool_key).input_schema
    ssh = schema["properties"]["project_source"]["properties"]["ssh"]["properties"]

    assert ssh["port"] == {"type": "integer", "minimum": 1, "maximum": 65535}


@pytest.mark.parametrize("tool_key", ["project-source-loader", "code-review-orchestrator"])
def test_code_review_top_level_ssh_port_schemas_publish_bounds(tool_key):
    schema = ToolRegistry().get(tool_key).input_schema

    assert schema["properties"]["ssh_port"] == {
        "type": "integer",
        "minimum": 1,
        "maximum": 65535,
    }
