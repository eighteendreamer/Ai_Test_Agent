"""Authenticated local operator identity; no credential material is returned."""
from fastapi import APIRouter, Depends, Response

from src.api.operator_identity import require_operator_permission
from src.schemas.operator_identity import OperatorPrincipal


router = APIRouter(prefix="/auth", tags=["auth"])


@router.get("/me", response_model=OperatorPrincipal)
async def current_operator(response: Response,
    principal: OperatorPrincipal = Depends(require_operator_permission("api.access"))):
    response.headers["Cache-Control"] = "no-store"
    return principal
