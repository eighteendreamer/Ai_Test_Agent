"""Individual opaque Bearer verification, following the API's constant-time check."""
from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import hmac
import logging
import re
import secrets

from src.schemas.operator_identity import OperatorCredentialConfig, OperatorPrincipal


logger = logging.getLogger(__name__)
TOKEN_PATTERN = re.compile(rb"qaop_([a-z0-9][a-z0-9_-]{0,63})\.([A-Za-z0-9_-]{43})")


class OperatorCredentialVerifier:
    def __init__(self, credentials=()):
        self._credentials = {}
        digests = set()
        for raw in credentials:
            credential = OperatorCredentialConfig.model_validate(raw)
            digest = credential.token_sha256
            if credential.credential_id in self._credentials or digest in digests:
                raise ValueError("Operator credential IDs and digests must be unique")
            self._credentials[credential.credential_id] = credential
            digests.add(digest)

    @property
    def configured(self):
        return bool(self._credentials)

    def authenticate(self, authorization: bytes) -> OperatorPrincipal | None:
        scheme, separator, token = authorization.partition(b" ")
        if not separator or scheme.lower() != b"bearer":
            return None
        token = token.strip()
        match = TOKEN_PATTERN.fullmatch(token)
        if match is None:
            return None
        credential = self._credentials.get(match[1].decode("ascii"))
        reason = None
        if credential is None:
            reason = "unknown_credential"
        elif not hmac.compare_digest(hashlib.sha256(token).hexdigest(), credential.token_sha256):
            reason = "credential_mismatch"
        elif not credential.enabled:
            reason = "credential_disabled"
        elif credential.expires_at is not None and credential.expires_at <= datetime.now(timezone.utc):
            reason = "credential_expired"
        elif "api.access" not in credential.permissions:
            reason = "api_access_unavailable"
        if reason is not None:
            logger.warning("operator_credential_rejected", extra={"operator_auth_reason": reason,
                "operator_credential_id": credential.credential_id if credential is not None else None})
            return None
        return OperatorPrincipal(subject=credential.subject, credential_id=credential.credential_id,
            permissions=credential.permissions, expires_at=credential.expires_at)


def issue_operator_credential(*, credential_id, subject, permissions, expires_at=None):
    """Return a fresh 256-bit credential once; configuration retains only its digest."""
    token = f"qaop_{credential_id}." + secrets.token_urlsafe(32)
    record = OperatorCredentialConfig(credential_id=credential_id, subject=subject,
        token_sha256=hashlib.sha256(token.encode("ascii")).hexdigest(),
        permissions=permissions, expires_at=expires_at)
    return token, record
