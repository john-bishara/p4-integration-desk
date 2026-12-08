"""Request-scoped dependencies read from app.state."""

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Any, cast

from fastapi import Depends, HTTPException, Request
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.core.config import Settings
from p4desk.core.enums import Role
from p4desk.core.security import AuthError, decode_token
from p4desk.db.models import User


def get_settings_dep(request: Request) -> Settings:
    return cast(Settings, request.app.state.settings)


def get_redis(request: Request) -> Redis:
    return cast(Redis, request.app.state.redis)


def get_arq(request: Request) -> Any:
    return request.app.state.arq


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    async with request.app.state.sessionmaker() as session:
        yield session


# ---------- auth ----------


@dataclass(frozen=True)
class CurrentUser:
    id: uuid.UUID
    workspace_id: uuid.UUID
    role: Role


_UNAUTHORIZED = {"WWW-Authenticate": "Bearer"}


async def get_current_user(request: Request) -> CurrentUser:
    """Bearer JWT -> the users row named by `sub`. Role and workspace come from the row, not the token.

    Issuer and audience must match the settings, and the token's `ver` must equal the row's `token_version`, which
    logout and a password change bump, so every earlier token stops working at once (L-5).
    Uses its own short session so a long-lived response (SSE) never pins a DB connection.
    """
    scheme, _, token = (request.headers.get("authorization") or "").partition(" ")
    if scheme.lower() != "bearer" or not token.strip():
        raise HTTPException(401, "not_authenticated", headers=_UNAUTHORIZED)
    settings = get_settings_dep(request)
    try:
        claims = decode_token(
            token.strip(), settings.jwt_secret, issuer=settings.jwt_issuer, audience=settings.jwt_audience
        )
    except AuthError:
        raise HTTPException(401, "invalid_token", headers=_UNAUTHORIZED) from None
    async with request.app.state.sessionmaker() as s:
        user = await s.get(User, claims.user_id)
    if user is None or user.token_version != claims.version:
        raise HTTPException(401, "invalid_token", headers=_UNAUTHORIZED)
    return CurrentUser(id=user.id, workspace_id=user.workspace_id, role=Role(user.role))


def require_roles(*allowed: Role) -> Callable[[CurrentUser], Awaitable[CurrentUser]]:
    async def dep(user: Annotated[CurrentUser, Depends(get_current_user)]) -> CurrentUser:
        if user.role not in allowed:
            raise HTTPException(403, "forbidden")
        return user

    return dep


def get_runner(request: Request) -> Any:
    """The app's TriageRunner, built lazily from the app's own settings, sessionmaker and Redis."""
    runner = getattr(request.app.state, "runner", None)
    if runner is None:
        from p4desk.agent.runner import TriageRunner, default_deps

        settings = get_settings_dep(request)
        deps = default_deps(settings, request.app.state.sessionmaker, request.app.state.redis)
        runner = TriageRunner(deps, settings.checkpoint_database_url)
        request.app.state.runner = runner
    return runner
