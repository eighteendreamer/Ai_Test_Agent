"""Server-owned operator identities, never caller-declared actor fields."""
from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timedelta, timezone

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
import pytest

from src.api.api_auth_middleware import APIAuthenticationMiddleware


def credential(**changes):
    token = "qaop_review." + secrets.token_urlsafe(32)
    record = {"credential_id": "review", "subject": "operator-reviewer",
        "token_sha256": hashlib.sha256(token.encode()).hexdigest(),
        "permissions": ["api.access", "framework.approvals.adjudicate"]}
    return token, {**record, **changes}


def application(record):
    app = FastAPI()
    shared = secrets.token_urlsafe(32)
    app.add_middleware(APIAuthenticationMiddleware, api_token=shared,
        api_v1_prefix="/api/v1", app_env="test", operator_credentials=[record])

    @app.get("/api/v1/operator-probe")
    async def identity(request: Request):
        principal = getattr(request.state, "operator_principal", None)
        return principal.model_dump(mode="json") if principal is not None else None

    return app, shared


def test_personal_bearer_resolves_only_server_configured_identity_and_permissions(caplog):
    token, record = credential()
    app, shared = application(record)
    client = TestClient(app)
    response = client.get("/api/v1/operator-probe?actor_id=forged", headers={
        "Authorization": "Bearer " + token, "X-Actor-Id": "forged"})
    assert response.status_code == 200
    assert response.json() == {"issuer": "local", "subject": record["subject"],
        "credential_id": record["credential_id"], "permissions": record["permissions"]}
    assert client.get("/api/v1/operator-probe", headers={"Authorization": "Bearer " + shared}).json() is None
    assert token not in caplog.text and record["token_sha256"] not in caplog.text


@pytest.mark.parametrize("change", ["disabled", "expired", "no_api_access", "wrong_secret", "unknown_id", "duplicate_header"])
def test_invalid_or_inactive_personal_credentials_do_not_authenticate(change, caplog):
    token, record = credential()
    if change == "disabled":
        record["enabled"] = False
    elif change == "expired":
        record["expires_at"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    elif change == "no_api_access":
        record["permissions"] = []
    elif change == "wrong_secret":
        token = "qaop_review." + secrets.token_urlsafe(32)
    elif change == "unknown_id":
        token = token.replace("qaop_review.", "qaop_unknown.")
    app, _ = application(record)
    headers = [("Authorization", "Bearer " + token)]
    if change == "duplicate_header":
        headers.append(("Authorization", "Bearer " + token))
    assert TestClient(app).get("/api/v1/operator-probe", headers=headers).status_code == 401
    from src.core.log_format import ContextFormatter

    rendered = "\n".join(ContextFormatter("%(message)s").format(item) for item in caplog.records)
    assert token not in rendered and record["token_sha256"] not in rendered


def test_formal_operator_permission_rejects_shared_bearer_and_forged_actor():
    from src.api.operator_identity import require_operator_permission

    token, record = credential(permissions=["api.access"])
    app, shared = application(record)

    @app.post("/api/v1/formal-probe")
    async def formal(principal=Depends(require_operator_permission("framework.approvals.adjudicate"))):
        return {"subject": principal.subject}

    client = TestClient(app)
    for bearer in (shared, token):
        assert client.post("/api/v1/formal-probe?actor_id=forged",
            headers={"Authorization": "Bearer " + bearer, "X-Actor-Id": "forged"}).status_code == 403


def test_formal_operator_permission_accepts_individual_credential():
    from src.api.operator_identity import require_operator_permission

    token, record = credential()
    app, _ = application(record)

    @app.post("/api/v1/formal-probe")
    async def formal(principal=Depends(require_operator_permission("framework.approvals.adjudicate"))):
        return {"subject": principal.subject}

    response = TestClient(app).post("/api/v1/formal-probe", headers={"Authorization": "Bearer " + token})
    assert response.status_code == 200 and response.json() == {"subject": record["subject"]}


def test_generated_credential_configuration_round_trips_without_the_plaintext_secret():
    from src.application.security.operator_credentials import OperatorCredentialVerifier, issue_operator_credential
    from src.schemas.operator_identity import OperatorCredentialConfig

    token, record = issue_operator_credential(credential_id="issued", subject="operator-issued", permissions=["api.access"])
    serialized = record.model_dump_json()
    assert token not in serialized
    restored = OperatorCredentialConfig.model_validate_json(serialized)
    principal = OperatorCredentialVerifier([restored]).authenticate(("Bearer " + token).encode())
    assert principal.subject == "operator-issued"


@pytest.mark.parametrize("change", ["duplicate_id", "duplicate_digest", "unknown_permission", "plaintext_digest"])
def test_operator_configuration_rejects_ambiguous_or_invalid_credentials(change):
    from src.application.security.operator_credentials import OperatorCredentialVerifier

    token, first = credential()
    _, second = credential(credential_id="other")
    if change == "duplicate_id":
        second["credential_id"] = first["credential_id"]
    elif change == "duplicate_digest":
        second["token_sha256"] = first["token_sha256"]
    elif change == "unknown_permission":
        second["permissions"] = ["admin.all"]
    else:
        second["token_sha256"] = token
    with pytest.raises(ValueError) as caught:
        OperatorCredentialVerifier([first, second])
    assert token not in str(caught.value)


def test_real_main_and_settings_consume_server_configured_personal_credentials():
    from tests.test_api_authentication import _run_python

    token, record = credential()
    script = '''
import os
from fastapi.testclient import TestClient
from src.main import app, settings
assert len(settings.operator_credentials) == 1
client=TestClient(app)
response=client.get('/api/v1/auth/me',headers={'Authorization':'Bearer '+os.environ['TEST_OPERATOR_CREDENTIAL']})
assert response.status_code==200 and response.json()['subject']=='operator-reviewer'
assert response.headers['cache-control']=='no-store'
assert 'token_sha256' not in response.json()
assert client.get('/api/v1/auth/me',headers={'Authorization':'Bearer '+os.environ['API_AUTH_TOKEN']}).status_code==403
'''
    result = _run_python(script, OPERATOR_CREDENTIALS=json.dumps([record]),
        API_AUTH_TOKEN=secrets.token_urlsafe(32), TEST_OPERATOR_CREDENTIAL=token)
    assert result.returncode == 0, result.stdout + result.stderr


def test_cold_worker_environment_preserves_configured_personal_credentials(tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    from src.core.config import get_settings
    from src.schemas.operator_identity import OperatorCredentialConfig
    from tests.test_execution_worker_cli import child_environment

    token, record = credential()
    settings = get_settings().model_copy(deep=True)
    settings.operator_credentials = [OperatorCredentialConfig.model_validate(record)]
    settings.api_auth_token = None
    env = child_environment(settings)
    env['TEST_OPERATOR_CREDENTIAL'] = token
    server = Path(__file__).resolve().parents[1]
    script = '''
import os,sys
sys.path.insert(0,sys.argv[1])
from fastapi.testclient import TestClient
from src.main import app,settings
assert len(settings.operator_credentials)==1
response=TestClient(app).get('/api/v1/auth/me',headers={
    'Authorization':'Bearer '+os.environ['TEST_OPERATOR_CREDENTIAL']})
assert response.status_code==200
assert response.json()['subject']=='operator-reviewer'
assert response.headers['Cache-Control']=='no-store'
assert 'token_sha256' not in response.json()
print('cold personal identity verified')
'''
    result = subprocess.run([sys.executable, '-I', '-B', '-c', script, str(server)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stdout + result.stderr
    assert token not in result.stdout + result.stderr
    assert result.stdout.strip() == 'cold personal identity verified'


def test_operator_id_substitution_cannot_borrow_another_persons_permissions():
    from src.application.security.operator_credentials import OperatorCredentialVerifier, issue_operator_credential

    reader, read_config = issue_operator_credential(credential_id="reader", subject="operator-reader", permissions=["api.access"])
    _, review_config = issue_operator_credential(credential_id="reviewer", subject="operator-reviewer",
        permissions=["api.access", "framework.approvals.adjudicate"])
    verifier = OperatorCredentialVerifier([read_config, review_config])
    assert verifier.authenticate(("Bearer " + reader).encode()).permissions == ("api.access",)
    assert verifier.authenticate(("Bearer " + reader.replace("qaop_reader.", "qaop_reviewer.")).encode()) is None


def test_settings_errors_do_not_render_a_misplaced_plaintext_operator_secret():
    from src.core.config import Settings, get_settings

    token, record = credential()
    record["token_sha256"] = token
    settings = get_settings()
    values = {name: getattr(settings, name) for name in Settings.model_fields}
    values["operator_credentials"] = [record]
    with pytest.raises(ValueError) as caught:
        Settings.model_validate(values)
    assert token not in str(caught.value)


@pytest.mark.asyncio
async def test_permission_checks_the_credential_deadline_again_after_authentication(monkeypatch):
    from fastapi import HTTPException
    from src.api import operator_identity
    from src.application.security.operator_credentials import OperatorCredentialVerifier

    deadline = datetime.now(timezone.utc) + timedelta(minutes=1)
    token, record = credential(expires_at=deadline)
    principal = OperatorCredentialVerifier([record]).authenticate(("Bearer " + token).encode())
    assert principal is not None

    class AfterDeadline:
        @staticmethod
        def now(_timezone):
            return deadline + timedelta(seconds=1)

    monkeypatch.setattr(operator_identity, "datetime", AfterDeadline, raising=False)
    request = Request({"type": "http", "state": {"operator_principal": principal}})
    with pytest.raises(HTTPException) as caught:
        await operator_identity.require_operator_permission("framework.approvals.adjudicate")(request)
    assert caught.value.status_code == 403
