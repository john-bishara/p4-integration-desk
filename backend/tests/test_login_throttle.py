"""Login throttle on POST /api/v1/auth/token: failed attempts counted per e-mail and per client IP in Redis."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.core.enums import Role
from tests._api import PASSWORD, ApiEnv, api_env, make_user, make_ws, settings

URL = "/api/v1/auth/token"
WINDOW_S = 900


@pytest.fixture
async def env(pg_url: str, redis_url: str, pg_url_psycopg: str, db_session: AsyncSession) -> AsyncIterator[ApiEnv]:
    cfg = settings(pg_url, redis_url, pg_url_psycopg).model_copy(
        update={"login_max_failures_per_email": 5, "login_max_failures_per_ip": 8, "login_window_s": WINDOW_S}
    )
    async for e in api_env(cfg):
        yield e


async def _login(env: ApiEnv, email: str, password: str) -> Any:
    return await env.client.post(URL, data={"email": email, "password": password})


def _assert_throttled(r: Any) -> None:
    assert r.status_code == 429
    assert r.json() == {"detail": "too_many_attempts"}
    assert 0 < int(r.headers["retry-after"]) <= WINDOW_S


async def test_sixth_failure_is_429_with_retry_after(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.engineer)
    for _ in range(5):
        assert (await _login(env, u.email, "wrong")).status_code == 401
    _assert_throttled(await _login(env, u.email, "wrong"))


async def test_correct_password_during_lockout_is_still_429(
    env: ApiEnv, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.engineer)
    for _ in range(5):
        await _login(env, u.email, "wrong")
    import p4desk.api.v1.auth as auth

    checked: list[str] = []
    real = auth.verify_password
    monkeypatch.setattr(auth, "verify_password", lambda pw, h: checked.append(pw) or real(pw, h))
    _assert_throttled(await _login(env, f"  {u.email.upper()} ", PASSWORD))  # normalised e-mail shares the counter
    assert checked == []  # the password is never checked while locked out


async def test_unknown_email_is_counted_too(env: ApiEnv) -> None:
    for _ in range(5):
        assert (await _login(env, "nobody@test.invalid", "x")).status_code == 401
    _assert_throttled(await _login(env, "nobody@test.invalid", "x"))  # same answer as a real account: no enumeration


async def test_success_resets_email_counter(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.engineer)
    for _ in range(4):
        await _login(env, u.email, "wrong")
    assert (await _login(env, u.email, PASSWORD)).status_code == 200
    for _ in range(3):  # 4 + 3 would be over the e-mail limit without the reset; still under the IP limit (8)
        assert (await _login(env, u.email, "wrong")).status_code == 401


async def test_per_ip_limit_across_different_emails(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.engineer)
    for i in range(8):
        assert (await _login(env, f"spray{i}@test.invalid", "x")).status_code == 401
    _assert_throttled(await _login(env, "fresh@test.invalid", "x"))
    _assert_throttled(await _login(env, u.email, PASSWORD))  # an untouched account from the same IP too


async def test_successful_logins_never_fill_the_ip_bucket(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.engineer)
    for _ in range(10):  # more than the IP limit (8)
        assert (await _login(env, u.email, PASSWORD)).status_code == 200
    for i in range(8):  # the IP still has its full allowance of failures
        assert (await _login(env, f"spray{i}@test.invalid", "x")).status_code == 401


async def test_refused_attempts_do_not_add_to_the_ip_bucket(env: ApiEnv) -> None:
    for _ in range(5):
        await _login(env, "locked@test.invalid", "x")
    for _ in range(10):  # a locked-out user hammering retry
        assert (await _login(env, "locked@test.invalid", "x")).status_code == 429
    for i in range(3):  # the shared IP keeps its remaining 3 failures (8 - 5)
        assert (await _login(env, f"other{i}@test.invalid", "x")).status_code == 401
    _assert_throttled(await _login(env, "other-last@test.invalid", "x"))


async def test_concurrent_guesses_cannot_overshoot_the_limit(env: ApiEnv) -> None:
    rs = await asyncio.gather(*(_login(env, "race@test.invalid", "x") for _ in range(7)))
    assert sorted(r.status_code for r in rs) == [401] * 5 + [429] * 2  # counted before the password is checked


async def test_redis_unavailable_fails_closed(env: ApiEnv, monkeypatch: pytest.MonkeyPatch) -> None:
    dead = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=1)
    monkeypatch.setattr(env.app.state, "redis", dead)
    r = await _login(env, "a@test.invalid", PASSWORD)
    assert r.status_code == 503 and r.json() == {"detail": "throttle_unavailable"}
    await dead.aclose()
