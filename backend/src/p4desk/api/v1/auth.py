"""POST /api/v1/auth/token: e-mail + password form -> bearer JWT. POST /api/v1/auth/logout: revoke every token.

Throttled: attempts are counted in Redis fixed windows before the password is checked, so concurrent guesses
cannot overshoot a limit. Three counters (L-4):
- per (normalised e-mail, client IP), `LOGIN_MAX_FAILURES_PER_EMAIL` (5): what a guesser from one address meets;
- per e-mail from any address, `LOGIN_MAX_FAILURES_PER_EMAIL_ANY_IP` (50): a backstop against guesses spread over
  many addresses, high enough that one address cannot lock an account out by itself;
- per client IP, `LOGIN_MAX_FAILURES_PER_IP` (20).
Over any limit the route answers 429 without checking the password, until that window ends. Unknown e-mails count the
same as real ones (no enumeration). Every attempt that does not end in a failed check gives its hits back (a 429,
an error before the verdict, a success), so only failures add up; a success also clears that (e-mail, IP) counter.
If Redis cannot be reached the route fails closed with 503 `throttle_unavailable`.

Tokens carry `iss`, `aud` and the user's `token_version` (`ver`); logout bumps the version, so every token issued to
that user before it stops working (L-5).
"""

import asyncio
from typing import Annotated

import structlog
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import JSONResponse, Response
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select

from p4desk.api.deps import CurrentUser, get_current_user, get_redis, get_settings_dep
from p4desk.core import ratelimit
from p4desk.core.config import Settings
from p4desk.core.enums import Role
from p4desk.core.security import dummy_password_hash, issue_token, verify_password
from p4desk.db.models import User
from p4desk.db.repositories import bump_token_version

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
    client_ip = request.client.host if request.client else "unknown"
    pair_key = ratelimit.email_ip_key(normalised, client_ip)
    email_key = ratelimit.email_key(normalised)
    ip_key = ratelimit.ip_key(client_ip)
    keys = (pair_key, email_key, ip_key)
    window = settings.login_window_s
    try:
        pair_n, pair_wait = await ratelimit.hit(redis, pair_key, window)
        email_n, email_wait = await ratelimit.hit(redis, email_key, window)
        ip_n, ip_wait = await ratelimit.hit(redis, ip_key, window)
    except (RedisError, OSError) as exc:
        log.error("login_throttle_unavailable", error_type=type(exc).__name__)
        return JSONResponse({"detail": "throttle_unavailable"}, status_code=503)
    waits = []
    if pair_n > settings.login_max_failures_per_email:
        waits.append(pair_wait)
    if email_n > settings.login_max_failures_per_email_any_ip:
        waits.append(email_wait)
    if ip_n > settings.login_max_failures_per_ip:
        waits.append(ip_wait)
    if waits:
        log.warning(
            "login_throttled",
            by_email=pair_n > settings.login_max_failures_per_email,
            by_email_any_ip=email_n > settings.login_max_failures_per_email_any_ip,
        )
        await _give_back(redis, *keys)  # a refused attempt is not a failure: retries never add up
        return JSONResponse({"detail": "too_many_attempts"}, status_code=429, headers={"Retry-After": str(max(waits))})

    try:
        async with request.app.state.sessionmaker() as s:
            user = (await s.execute(select(User).where(User.email == normalised))).scalar_one_or_none()
        stored = user.password_hash if user is not None else await asyncio.to_thread(dummy_password_hash)
        ok = await asyncio.to_thread(verify_password, password, stored)  # scrypt is CPU-bound: off the event loop
    except BaseException:  # no verdict (DB down, cancelled): not a failure either
        await _give_back(redis, *keys)
        raise
    if user is None or not ok:
        return JSONResponse({"detail": "invalid_credentials"}, status_code=401, headers={"WWW-Authenticate": "Bearer"})
    try:
        await redis.delete(pair_key)
    except (RedisError, OSError) as exc:  # the credentials were right; a stale counter only expires later
        log.warning("login_throttle_reset_failed", error_type=type(exc).__name__)
    # Failures from other addresses (the any-IP e-mail counter) and this IP's earlier failures stay counted.
    await _give_back(redis, email_key, ip_key)
    role = Role(user.role)
    try:
        access = issue_token(
            user.id,
            role,
            settings.jwt_secret,
            settings.jwt_ttl_s,
            version=user.token_version,
            issuer=settings.jwt_issuer,
            audience=settings.jwt_audience,
        )
    except ValueError:  # JWT_SECRET shorter than 32 chars
        log.error("jwt_secret_invalid")
        return JSONResponse({"detail": "server_misconfigured"}, status_code=500)
    return JSONResponse({"access_token": access, "token_type": "bearer", "role": role.value})


@router.post("/logout", status_code=204)
async def logout(request: Request, user: Annotated[CurrentUser, Depends(get_current_user)]) -> Response:
    """Revoke every token issued to the caller so far (all sessions): the user's token_version goes up by one."""
    async with request.app.state.sessionmaker() as s:
        await bump_token_version(s, user.id)
        await s.commit()
    log.info("logout", user_id=str(user.id))
    return Response(status_code=204)
