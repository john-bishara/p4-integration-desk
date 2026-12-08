"""POST /api/v1/auth/token: e-mail + password form -> bearer JWT."""

import asyncio
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse
from sqlalchemy import select

from p4desk.api.deps import get_settings_dep
from p4desk.core.config import Settings
from p4desk.core.enums import Role
from p4desk.core.security import dummy_password_hash, issue_token, verify_password
from p4desk.db.models import User

router = APIRouter(prefix="/api/v1/auth")
log = structlog.get_logger(__name__)

MAX_FIELD = 256


@router.post("/token")
async def token(
    request: Request,
    email: Annotated[str, Form(max_length=MAX_FIELD)],
    password: Annotated[str, Form(max_length=MAX_FIELD)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
) -> JSONResponse:
    async with request.app.state.sessionmaker() as s:
        user = (await s.execute(select(User).where(User.email == email.strip().lower()))).scalar_one_or_none()
    stored = user.password_hash if user is not None else await asyncio.to_thread(dummy_password_hash)
    ok = await asyncio.to_thread(verify_password, password, stored)  # scrypt is CPU-bound: off the event loop
    if user is None or not ok:
        return JSONResponse({"detail": "invalid_credentials"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    role = Role(user.role)
    try:
        access = issue_token(user.id, role, settings.jwt_secret, settings.jwt_ttl_s)
    except ValueError:  # JWT_SECRET shorter than 32 chars
        log.error("jwt_secret_invalid")
        return JSONResponse({"detail": "server_misconfigured"}, status_code=500)
    return JSONResponse({"access_token": access, "token_type": "bearer", "role": role.value})
