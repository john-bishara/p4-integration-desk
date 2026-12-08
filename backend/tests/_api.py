"""Shared helpers for the API tests (not a test module)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
from cryptography.fernet import Fernet
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.api.main import create_app
from p4desk.core.config import Settings
from p4desk.core.enums import Role
from p4desk.core.security import hash_password, issue_token
from p4desk.db.models import User
from p4desk.db.repositories import create_workspace

KEY = Fernet.generate_key().decode()
JWT_SECRET = "test-jwt-secret-" + "x" * 32
PASSWORD = "correct horse battery staple"
_HASH = hash_password(PASSWORD)  # scrypt once per test session, not per user


@dataclass
class FakeArq:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = field(default_factory=list)

    async def enqueue_job(self, name: str, *args: Any, **kwargs: Any) -> object:
        self.calls.append((name, args, kwargs))
        return object()


def settings(pg_url: str, redis_url: str, pg_url_psycopg: str) -> Settings:
    return Settings(
        database_url=pg_url,
        checkpoint_database_url=pg_url_psycopg,
        redis_url=redis_url,
        fernet_key=KEY,
        jwt_secret=JWT_SECRET,
        embedder="fake",
        llm_mode="off",
    )


async def make_ws(s: AsyncSession, name: str | None = None, secrets: dict[str, str] | None = None) -> uuid.UUID:
    ws = await create_workspace(s, name or f"w{uuid.uuid4().hex[:6]}", secrets or {"stripe": "whsec_x"}, KEY)
    await s.commit()
    return ws.id


async def make_user(s: AsyncSession, workspace_id: uuid.UUID, role: Role, email: str | None = None) -> User:
    u = User(
        workspace_id=workspace_id,
        email=email or f"{role.value}-{uuid.uuid4().hex[:8]}@test.invalid",
        password_hash=_HASH,
        role=role,
    )
    s.add(u)
    await s.commit()
    return u


def bearer(user: User) -> dict[str, str]:
    return {"Authorization": f"Bearer {issue_token(user.id, user.role, JWT_SECRET, 600)}"}


@dataclass
class ApiEnv:
    app: FastAPI
    client: httpx.AsyncClient
    arq: FakeArq


async def api_env(cfg: Settings) -> AsyncIterator[ApiEnv]:
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        fake = FakeArq()
        app.state.arq = fake
        await app.state.redis.flushdb()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            yield ApiEnv(app, c, fake)
