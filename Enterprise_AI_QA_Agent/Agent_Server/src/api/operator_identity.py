"""Personal authority for formal operator actions, separate from shared API access."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from fastapi import HTTPException, Request

from src.schemas.operator_identity import OperatorPermission, OperatorPrincipal


logger = logging.getLogger(__name__)


def require_operator_permission(permission: OperatorPermission):
    async def require(request: Request) -> OperatorPrincipal:
        principal = getattr(request.state, "operator_principal", None)
        expired = (isinstance(principal, OperatorPrincipal) and principal.expires_at is not None
            and principal.expires_at <= datetime.now(timezone.utc))
        if not isinstance(principal, OperatorPrincipal) or permission not in principal.permissions or expired:
            logger.warning("operator_permission_rejected", extra={"operator_permission": permission,
                "operator_auth_reason": "credential_expired" if expired else "personal_permission_unavailable",
                "operator_credential_id": principal.credential_id if isinstance(principal, OperatorPrincipal) else None})
            raise HTTPException(status_code=403, detail="An individual operator credential with this permission is required.",
                headers={"Cache-Control": "no-store"})
        logger.info("operator_permission_verified", extra={"operator_permission": permission,
            "operator_credential_id": principal.credential_id})
        return principal

    return require
