"""POST /api/v1/auth/token: e-mail + password form -> bearer JWT.

Throttled: attempts are counted per normalised e-mail and per client IP (socket address) in Redis fixed windows
before the password is checked, so concurrent guesses cannot overshoot the limit. Over either limit the route
answers 429 without checking the password, until the window ends. Unknown e-mails count the same as real ones (no
enumeration). Every attempt that does not end in a failed check gives its hits back (a 429, an error before the
verdict, a success), so only failures add up; a success also clears the e-mail counter. If Redis cannot be reached
the route fails closed with 503 `throttle_unavailable`.
"""

import asyncio
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select

from p4desk.api.deps import get_redis, get_settings_dep
from p4desk.core import ratelimit
from p4desk.core.config import Settings
from p4desk.core.enums import Role
from p4desk.core.security import dummy_password_hash, issue_token, verify_password
from p4desk.db.models import User

router = APIRouter(prefix="/api/v1/auth")
log = structlog.get_logger(__name__)

MAX_FIELD = 256


async def _give_back(redis: Redis, *keys: str) -> None:
    """Undo this request's hits so only failed attempts add up. Best effort: the window still expires."""
    try:
        for key in keys:
            await ratelimit.give_back(redis, key)
    except (RedisError, OSError) as exc:
        log.warning("login_throttle_give_back_failed", error_type=type(exc).__name__)


@router.post("/token")
async def token(
    request: Request,
    email: Annotated[str, Form(max_length=MAX_FIELD)],
    password: Annotated[str, Form(max_length=MAX_FIELD)],
    settings: Annotated[Settings, Depends(get_settings_dep)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> JSONResponse:
    normalised = email.strip().lower()
    email_key = ratelimit.email_key(normalised)
    ip_key = ratelimit.ip_key(request.client.host if request.client else "unknown")
    window = settings.login_window_s
    try:
        email_n, email_wait = await ratelimit.hit(redis, email_key, window)
        ip_n, ip_wait = await ratelimit.hit(redis, ip_key, window)
    except (RedisError, OSError) as exc:
        log.error("login_throttle_unavailable", error_type=type(exc).__name__)
        return JSONResponse({"detail": "throttle_unavailable"}, status_code=503)
    waits = [email_wait] if email_n > settings.login_max_failures_per_email else []
    if ip_n > settings.login_max_failures_per_ip:
        waits.append(ip_wait)
    if waits:
        log.warning("login_throttled", by_email=email_n > settings.login_max_failures_per_email)
        await _give_back(redis, email_key, ip_key)  # a refused attempt is not a failure: retries never add up
        return JSONResponse({"detail": "too_many_attempts"}, status_code=429, headers={"Retry-After": str(max(waits))})

    try:
        async with request.app.state.sessionmaker() as s:
            user = (await s.execute(select(User).where(User.email == normalised))).scalar_one_or_none()
        stored = user.password_hash if user is not None else await asyncio.to_thread(dummy_password_hash)
        ok = await asyncio.to_thread(verify_password, password, stored)  # scrypt is CPU-bound: off the event loop
    except BaseException:  # no verdict (DB down, cancelled): not a failure either
        await _give_back(redis, email_key, ip_key)
        raise
    if user is None or not ok:
        return JSONResponse({"detail": "invalid_credentials"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    try:
        await redis.delete(email_key)
    except (RedisError, OSError) as exc:  # the credentials were right; a stale counter only expires later
        log.warning("login_throttle_reset_failed", error_type=type(exc).__name__)
    await _give_back(redis, ip_key)  # the IP's earlier failures stay counted
    role = Role(user.role)
    try:
        access = issue_token(user.id, role, settings.jwt_secret, settings.jwt_ttl_s)
    except ValueError:  # JWT_SECRET shorter than 32 chars
        log.error("jwt_secret_invalid")
        return JSONResponse({"detail": "server_misconfigured"}, status_code=500)
    return JSONResponse({"access_token": access, "token_type": "bearer", "role": role.value})
