from pathlib import Path
import importlib.util
import json
import sys

import pytest


def load_cli():
    path = Path(__file__).resolve().parents[2] / 'scripts/run_code_governance_gate.py'
    spec = importlib.util.spec_from_file_location('governance_cli', path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    return cli


@pytest.mark.parametrize('status,expected', [('completed', 0), ('skipped', 1), ('failed', 1)])
def test_ci_reports_only_publish_auditable_counts_and_status(tmp_path, monkeypatch, capsys, status, expected):
    cli = load_cli()
    marker = 'PRIVATE_SCANNER_FIXTURE'
    runs = [{'scanner': 'bandit', 'status': status, 'stderr_excerpt': marker, 'command': marker}]
    async def exercise(arguments):
        return {'ok': True, 'status': 'completed', 'approval_decision': 'warning',
            'risk_score': {'score': 84, 'level': 'LOW'}, 'scanner_runs': runs,
            'metrics': {'changed_file_count': 2, 'finding_count': 1, 'extra': marker},
            'findings': [{'severity': 'medium', 'evidence': [marker]}],
            'report_json': {'scanner_runs': runs, 'diff': {'stat': marker}}, 'report_markdown': marker}
    monkeypatch.setattr(cli, 'run', exercise)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'argv', ['gate', '--run-external-scanners', '--external-scanners', 'bandit'])
    assert cli.main() == expected
    output = (tmp_path / 'governance-report.json').read_text(encoding='utf-8')
    text = (tmp_path / 'governance-report.md').read_text(encoding='utf-8')
    assert marker not in output + text + capsys.readouterr().out
    body = json.loads(output)
    assert body['ok'] is (expected == 0)
    assert body['risk_score']['score'] == 84 and '84' in text
    assert body['metrics']['finding_count'] == 1
    assert body['scanner_runs'] == [{'scanner': 'bandit', 'status': status}]
    assert status in text


def test_governance_failure_publishes_no_raw_error(tmp_path, monkeypatch, capsys):
    cli = load_cli()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, 'argv', ['gate', '--commit-range=--PRIVATE_INVALID_RANGE'])
    assert cli.main() == 1
    text = (tmp_path / 'governance-report.md').read_text(encoding='utf-8')
    output = (tmp_path / 'governance-report.json').read_text(encoding='utf-8')
    assert 'PRIVATE_INVALID_RANGE' not in output + text + capsys.readouterr().out
    assert json.loads(output)['approval_decision'] == 'blocked'
