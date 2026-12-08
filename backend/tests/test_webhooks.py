import asyncio
import json
import math
import statistics
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from redis.asyncio import Redis
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.api.main import create_app
from p4desk.core.config import Settings
from p4desk.core.security import sign_github, sign_stripe
from p4desk.db.models import WebhookDelivery
from p4desk.db.repositories import create_workspace

STRIPE_SECRET = "whsec_test"
GH_SECRET = "gh_test"


@dataclass
class FakeArq:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = field(default_factory=list)

    async def enqueue_job(self, name: str, *args: Any, **kwargs: Any) -> object:
        self.calls.append((name, args, kwargs))
        return object()


class FlakyArq(FakeArq):
    failures: int = 1

    async def enqueue_job(self, name: str, *args: Any, **kwargs: Any) -> object:
        if self.failures > 0:
            self.failures -= 1
            raise ConnectionError("redis down")
        return await super().enqueue_job(name, *args, **kwargs)


@dataclass
class Env:
    app: FastAPI
    client: httpx.AsyncClient
    ws_id: uuid.UUID
    arq: FakeArq
    session: AsyncSession
    redis: Redis


async def _make_env(pg_url: str, redis_url: str, db_session: AsyncSession, **overrides: Any) -> AsyncIterator[Env]:
    key = Fernet.generate_key().decode()
    ws = await create_workspace(db_session, "acme", {"stripe": STRIPE_SECRET, "github": GH_SECRET}, key)
    await db_session.commit()
    app = create_app(Settings(database_url=pg_url, redis_url=redis_url, fernet_key=key, **overrides))
    async with app.router.lifespan_context(app):
        fake = FakeArq()
        app.state.arq = fake
        await app.state.redis.flushdb()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            yield Env(app, c, ws.id, fake, db_session, app.state.redis)


@pytest.fixture
async def env(pg_url: str, redis_url: str, db_session: AsyncSession) -> AsyncIterator[Env]:
    async for e in _make_env(pg_url, redis_url, db_session):
        yield e


BAD_SIG_LIMIT = 3


@pytest.fixture
async def limited(pg_url: str, redis_url: str, db_session: AsyncSession) -> AsyncIterator[Env]:
    """Invalid-signature limit lowered to 3 per 60 s."""
    async for e in _make_env(
        pg_url, redis_url, db_session, webhook_invalid_sig_limit=BAD_SIG_LIMIT, webhook_invalid_sig_window_s=60
    ):
        yield e


async def _count(s: AsyncSession) -> int:
    s.expire_all()
    return (await s.execute(select(func.count()).select_from(WebhookDelivery))).scalar_one()


def _stripe(body: dict[str, Any] | bytes, secret: str = STRIPE_SECRET, age: int = 0) -> tuple[bytes, dict[str, str]]:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return raw, {"Stripe-Signature": sign_stripe(raw, secret, int(time.time()) - age)}


async def test_valid_stripe_is_stored_and_enqueued(env: Env) -> None:
    raw, h = _stripe({"id": "evt_1", "type": "invoice.paid"})
    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 202
    assert r.json()["status"] == "queued"
    assert r.headers["x-correlation-id"]
    assert await _count(env.session) == 1
    row = (await env.session.execute(select(WebhookDelivery))).scalar_one()
    assert row.signature_valid and row.signature_reason == "ok" and row.http_status == 202
    assert row.headers["stripe-signature"] == "<present>"
    assert str(row.id) == r.json()["delivery_id"]
    cid = r.headers["x-correlation-id"]
    assert env.arq.calls == [("triage_delivery", (str(row.id), cid), {"_job_id": str(row.id)})]


async def test_correlation_id_echoed(env: Env) -> None:
    raw, h = _stripe({"id": "evt_c"})
    r = await env.client.post(
        f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers={**h, "X-Correlation-Id": "abc123"}
    )
    assert r.headers["x-correlation-id"] == "abc123"


async def test_duplicate_is_acked_without_second_row_or_job(env: Env) -> None:
    raw, h = _stripe({"id": "evt_2"})
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    assert (await env.client.post(url, content=raw, headers=h)).status_code == 202
    r = await env.client.post(url, content=raw, headers=h)
    assert r.status_code == 202 and r.json() == {"status": "duplicate"}
    assert await _count(env.session) == 1
    assert len(env.arq.calls) == 1


async def test_redis_flushed_still_deduped_by_db(env: Env) -> None:
    raw, h = _stripe({"id": "evt_3"})
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    await env.client.post(url, content=raw, headers=h)
    await env.redis.flushdb()
    r = await env.client.post(url, content=raw, headers=h)
    assert r.status_code == 202 and r.json() == {"status": "duplicate"}
    assert await _count(env.session) == 1
    assert len(env.arq.calls) == 1


async def test_wrong_secret_is_401_but_stored_and_enqueued(env: Env) -> None:
    raw, h = _stripe({"id": "evt_4"}, secret="wrong")
    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 401
    assert r.json()["error"] == "signature_mismatch"
    row = (await env.session.execute(select(WebhookDelivery))).scalar_one()
    assert row.signature_valid is False and row.http_status == 401
    assert row.signature_reason == "signature_mismatch"
    assert r.json()["delivery_id"] == str(row.id)
    assert len(env.arq.calls) == 1


async def test_old_timestamp_is_401_timestamp_too_old(env: Env) -> None:
    raw, h = _stripe({"id": "evt_5"}, age=400)
    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 401 and r.json()["error"] == "timestamp_too_old"


async def test_non_json_valid_signed_is_400_and_not_stored(env: Env) -> None:
    raw, h = _stripe(b"not json at all")
    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 400 and r.json()["error"] == "invalid_json"
    assert await _count(env.session) == 0 and env.arq.calls == []


async def test_json_non_object_is_400(env: Env) -> None:
    raw, h = _stripe(b"[1,2]")
    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 400 and r.json()["error"] == "invalid_json"


async def test_missing_event_id_is_400(env: Env) -> None:
    raw, h = _stripe({"type": "x"})
    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 400 and r.json()["error"] == "missing_event_id"
    assert await _count(env.session) == 0


async def test_oversize_body_is_413(env: Env) -> None:
    raw = b"x" * (1_048_576 + 1)
    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw)
    assert r.status_code == 413
    assert await _count(env.session) == 0 and env.arq.calls == []


async def test_oversize_streamed_without_content_length_is_413(env: Env) -> None:
    async def gen() -> AsyncIterator[bytes]:
        for _ in range(17):
            yield b"x" * 65536

    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=gen())
    assert r.status_code == 413


async def test_unknown_provider_and_workspace_are_404(env: Env) -> None:
    assert (await env.client.post(f"/api/v1/webhooks/paypal/{env.ws_id}", content=b"{}")).status_code == 404
    assert (await env.client.post(f"/api/v1/webhooks/stripe/{uuid.uuid4()}", content=b"{}")).status_code == 404
    assert (await env.client.post("/api/v1/webhooks/stripe/not-a-uuid", content=b"{}")).status_code == 404


async def test_github_valid_is_202(env: Env) -> None:
    raw = json.dumps({"action": "opened"}).encode()
    h = {"X-Hub-Signature-256": sign_github(raw, GH_SECRET), "X-GitHub-Delivery": "gh-1"}
    r = await env.client.post(f"/api/v1/webhooks/github/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    row = (await env.session.execute(select(WebhookDelivery))).scalar_one()
    assert row.external_delivery_id == "gh-1" and row.headers["x-hub-signature-256"] == "<present>"


async def test_github_missing_delivery_header_is_400(env: Env) -> None:
    raw = b"{}"
    h = {"X-Hub-Signature-256": sign_github(raw, GH_SECRET)}
    r = await env.client.post(f"/api/v1/webhooks/github/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 400 and r.json()["error"] == "missing_event_id"


async def test_missing_fernet_key_is_500_server_misconfigured(pg_url: str, redis_url: str) -> None:
    app = create_app(Settings(database_url=pg_url, redis_url=redis_url, fernet_key=None))
    async with app.router.lifespan_context(app):
        app.state.arq = FakeArq()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post(f"/api/v1/webhooks/stripe/{uuid.uuid4()}", content=b"{}")
    assert r.status_code == 500 and r.json()["error"] == "server_misconfigured"


async def _sequential_ack_latency(env: Env, label: str) -> float:
    """50 signed Stripe posts one after another; returns the p95 of the stored `processing_ms` (receipt to just
    before the 202) and prints p50/p95/max."""
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    for i in range(50):
        raw, h = _stripe({"id": f"evt_lat_{i}", "type": "invoice.paid", "data": {"n": i}})
        assert (await env.client.post(url, content=raw, headers=h)).status_code == 202
    rows = (await env.session.execute(text("SELECT processing_ms FROM webhook_deliveries"))).all()
    assert all(r[0] is not None for r in rows)
    ms = sorted(float(r[0]) for r in rows)
    assert ms[0] > 0
    assert len(ms) == 50
    p50 = statistics.median(ms)
    p95 = ms[math.ceil(0.95 * len(ms)) - 1]
    print(f"{label} n=50 p50={p50}ms p95={p95}ms max={ms[-1]}ms")
    return p95


@pytest.mark.perf
async def test_ack_latency_p95_under_50ms(env: Env) -> None:
    """The shipped fix (DECISIONS #69): with the webhook outbox ON, on a local disk faster than Postgres' WAL disk,
    p95 < 50 ms. The default (outbox off) path is measured by the next test, which does not meet 50 ms here."""
    if env.app.state.outbox is None:  # P4_TEST_OUTBOX=0: the off path is the next test's job
        pytest.skip("measures the outbox path; P4_TEST_OUTBOX=0: see test_ack_latency_default_path_regression_bound")
    assert await _sequential_ack_latency(env, "ACK_LATENCY") < 50


# Loose regression bound for the default path (README-v2 "Gateway ack latency"): the 14 recorded outbox-off runs
# on this host had p95 193-2,843 ms (Windows, under heavy load from other projects; Postgres' WAL on a 7,200 rpm
# HDD, about 26-29 ms per commit fsync). 5,000 ms is about 1.75x the worst of them: it does not flake at the load
# measured, and still catches a regression of an order of magnitude over the typical 200-1,200 ms.
OUTBOX_OFF_P95_BOUND_MS = 5000


@pytest.mark.perf
async def test_ack_latency_default_path_regression_bound(
    pg_url: str, redis_url: str, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default configuration, outbox OFF (as in docker-compose.yml): the 202 waits for Postgres' synchronous
    commit. This does NOT meet the 50 ms target on this host: the commit's WAL fsync lands on a 7,200 rpm HDD (the
    Docker Desktop disk), 0 of 14 recorded runs met it. So it asserts only a loose regression bound
    (OUTBOX_OFF_P95_BOUND_MS, justified above) and prints the figures."""
    monkeypatch.setenv("WEBHOOK_OUTBOX_DIR", "")
    async for env in _make_env(pg_url, redis_url, db_session):
        assert env.app.state.outbox is None
        assert await _sequential_ack_latency(env, "ACK_LATENCY_OUTBOX_OFF") < OUTBOX_OFF_P95_BOUND_MS


@pytest.mark.perf
async def test_ack_latency_under_concurrent_load_report(env: Env) -> None:
    """Extra, informational (DECISIONS #69): 50 posts, 10 in flight at a time. Concurrent puts share one outbox
    fsync (group commit). Prints the figures; asserts only correctness, not a latency target."""
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"

    async def post(i: int) -> int:
        raw, h = _stripe({"id": f"evt_conc_{i}", "type": "invoice.paid", "data": {"n": i}})
        return (await env.client.post(url, content=raw, headers=h)).status_code

    for start in range(0, 50, 10):
        assert await asyncio.gather(*(post(i) for i in range(start, start + 10))) == [202] * 10
    rows = (await env.session.execute(text("SELECT processing_ms FROM webhook_deliveries"))).all()
    ms = sorted(float(r[0]) for r in rows if r[0] is not None)
    assert len(rows) == 50 and len(ms) == 50
    p95 = ms[math.ceil(0.95 * len(ms)) - 1]
    print(f"ACK_LATENCY_CONCURRENT n=50 c=10 p50={statistics.median(ms)}ms p95={p95}ms max={ms[-1]}ms")


async def test_forged_delivery_cannot_preclaim_event_id(env: Env) -> None:
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    raw, bad = _stripe({"id": "evt_X"}, secret="wrong")
    r1 = await env.client.post(url, content=raw, headers=bad)
    assert r1.status_code == 401
    forged = (await env.session.execute(select(WebhookDelivery))).scalar_one()
    assert forged.external_delivery_id.startswith("unverified:evt_X:")
    assert forged.headers["x-p4-claimed-delivery-id"] == "evt_X"
    raw, good = _stripe({"id": "evt_X"})
    r2 = await env.client.post(url, content=raw, headers=good)
    assert r2.status_code == 202 and r2.json()["status"] == "queued"
    assert await _count(env.session) == 2
    assert len(env.arq.calls) == 2


async def test_enqueue_failure_rolls_back_and_retry_succeeds(env: Env) -> None:
    flaky = FlakyArq()
    env.app.state.arq = flaky
    raw, h = _stripe({"id": "evt_Q"})
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    r1 = await env.client.post(url, content=raw, headers=h)
    assert r1.status_code == 503 and r1.json()["error"] == "queue_unavailable"
    assert await _count(env.session) == 0
    r2 = await env.client.post(url, content=raw, headers=h)
    assert r2.status_code == 202 and r2.json()["status"] == "queued"
    assert await _count(env.session) == 1
    assert len(flaky.calls) == 1


async def test_insert_failure_releases_key_and_retry_succeeds(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from p4desk.api.v1 import webhooks as w

    real = w.insert_delivery_id
    calls = {"n": 0}

    async def boom(*a: Any, **k: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return await real(*a, **k)

    monkeypatch.setattr(w, "insert_delivery_id", boom)
    raw, h = _stripe({"id": "evt_I"})
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    with pytest.raises(RuntimeError):
        await env.client.post(url, content=raw, headers=h)
    assert await env.redis.exists(f"dedup:{env.ws_id}:stripe:evt_I") == 0
    r = await env.client.post(url, content=raw, headers=h)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    assert await _count(env.session) == 1


async def test_enqueue_failure_with_failed_key_release_still_retries(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    env.app.state.arq = FlakyArq()

    async def bad_delete(*a: Any, **k: Any) -> int:
        raise ConnectionError("redis hiccup")

    monkeypatch.setattr(env.redis, "delete", bad_delete)
    raw, h = _stripe({"id": "evt_K"})
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    assert (await env.client.post(url, content=raw, headers=h)).status_code == 503
    assert await env.redis.exists(f"dedup:{env.ws_id}:stripe:evt_K") == 1  # stale key left behind
    r = await env.client.post(url, content=raw, headers=h)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    assert await _count(env.session) == 1


async def test_concurrent_identical_posts_yield_one_row_one_job(env: Env) -> None:
    raw, h = _stripe({"id": "evt_C"})
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    rs = await asyncio.gather(*[env.client.post(url, content=raw, headers=h) for _ in range(2)])
    assert sorted(r.json()["status"] for r in rs) == ["duplicate", "queued"]
    assert await _count(env.session) == 1
    assert len(env.arq.calls) == 1


_BODIES = [
    b'{"id":"evt_n","x":NaN}',
    b'{"id":"evt_n","x":Infinity}',
    rb'{"id":"evt_n","x":"a\u0000b"}',
    b'{"id":"evt_n","x":1e999}',
    b'{"id":"evt_n","x":-1e999}',
    rb'{"id":"evt_n","x":"\ud800"}',
    rb'{"id":"evt_n","\udfff":1}',
]


@pytest.mark.parametrize("body", _BODIES)
async def test_jsonb_unsafe_json_is_400(env: Env, body: bytes) -> None:
    raw, h = _stripe(body)
    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 400 and r.json()["error"] == "invalid_json"
    assert await _count(env.session) == 0


async def test_deeply_nested_json_is_400(env: Env) -> None:
    raw, h = _stripe(b"[" * 100_000 + b"]" * 100_000)
    r = await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)
    assert r.status_code == 400 and r.json()["error"] == "invalid_json"
    assert await _count(env.session) == 0


async def test_bad_correlation_id_replaced_and_client_p4_headers_dropped(env: Env) -> None:
    raw, h = _stripe({"id": "evt_H"})
    r = await env.client.post(
        f"/api/v1/webhooks/stripe/{env.ws_id}",
        content=raw,
        headers={**h, "X-Correlation-Id": "bad id!\t", "X-P4-Claimed-Delivery-Id": "spoof"},
    )
    assert r.headers["x-correlation-id"] != "bad id!\t" and len(r.headers["x-correlation-id"]) == 32
    row = (await env.session.execute(select(WebhookDelivery))).scalar_one()
    assert "x-p4-claimed-delivery-id" not in row.headers


# ---------- invalid-signature rate limit ----------


async def _bad_post(env: Env, n: int, provider: str = "stripe") -> httpx.Response:
    if provider == "stripe":
        raw, h = _stripe({"id": f"evt_bad_{n}"}, secret="wrong")
    else:
        raw = json.dumps({"action": "opened"}).encode()
        h = {"X-Hub-Signature-256": sign_github(raw, "wrong"), "X-GitHub-Delivery": f"gh-bad-{n}"}
    return await env.client.post(f"/api/v1/webhooks/{provider}/{env.ws_id}", content=raw, headers=h)


async def test_invalid_signatures_under_the_limit_are_stored_and_enqueued(limited: Env) -> None:
    for i in range(BAD_SIG_LIMIT):
        r = await _bad_post(limited, i)
        assert r.status_code == 401 and r.json()["error"] == "signature_mismatch"
    assert await _count(limited.session) == BAD_SIG_LIMIT
    assert len(limited.arq.calls) == BAD_SIG_LIMIT


async def test_invalid_signatures_over_the_limit_are_429_and_not_stored(limited: Env) -> None:
    for i in range(BAD_SIG_LIMIT):
        await _bad_post(limited, i)
    r = await _bad_post(limited, 99)
    assert r.status_code == 429 and r.json() == {"error": "rate_limited"}
    assert 0 < int(r.headers["retry-after"]) <= 60
    assert r.headers["x-correlation-id"]
    assert await _count(limited.session) == BAD_SIG_LIMIT
    assert len(limited.arq.calls) == BAD_SIG_LIMIT
    # the counter is per (workspace, provider): GitHub posts to the same workspace are not limited yet
    assert (await _bad_post(limited, 0, provider="github")).status_code == 401


async def test_valid_signatures_are_never_limited(limited: Env) -> None:
    for i in range(BAD_SIG_LIMIT + 2):
        await _bad_post(limited, i)
    url = f"/api/v1/webhooks/stripe/{limited.ws_id}"
    for i in range(BAD_SIG_LIMIT + 2):
        raw, h = _stripe({"id": f"evt_good_{i}"})
        r = await limited.client.post(url, content=raw, headers=h)
        assert r.status_code == 202 and r.json()["status"] == "queued"
    assert len(limited.arq.calls) == 2 * BAD_SIG_LIMIT + 2


async def test_invalid_signature_with_redis_down_fails_closed(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    dead = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=1)
    monkeypatch.setattr(env.app.state, "redis", dead)
    r = await _bad_post(env, 0)
    assert r.status_code == 503 and r.json() == {"error": "rate_limit_unavailable"}
    assert await _count(env.session) == 0 and env.arq.calls == []
    await dead.aclose()


# ---------- decrypted-secret cache (ack latency, DECISIONS #59) ----------


def _count_secret_reads(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    from p4desk.api.v1 import webhooks as w

    real = w.get_workspace_secret
    reads: list[int] = []

    async def counted(*a: Any, **k: Any) -> Any:
        reads.append(1)
        return await real(*a, **k)

    monkeypatch.setattr(w, "get_workspace_secret", counted)
    return reads


async def test_secret_is_cached_between_posts(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _count_secret_reads(monkeypatch)
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    for i in range(3):
        raw, h = _stripe({"id": f"evt_c{i}"})
        assert (await env.client.post(url, content=raw, headers=h)).status_code == 202
    assert len(reads) == 1


async def test_rotated_secret_takes_effect_at_once(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    from p4desk.db.models import Workspace

    reads = _count_secret_reads(monkeypatch)
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    raw, h = _stripe({"id": "evt_r1"})
    assert (await env.client.post(url, content=raw, headers=h)).status_code == 202  # caches the old secret
    enc = Fernet(env.app.state.settings.fernet_key).encrypt(b"whsec_rotated").decode()
    ws = await env.session.get(Workspace, env.ws_id)
    assert ws is not None
    ws.webhook_secrets_enc = {"stripe": enc}
    await env.session.commit()
    raw, h = _stripe({"id": "evt_r2"}, secret="whsec_rotated")
    r = await env.client.post(url, content=raw, headers=h)
    assert r.status_code == 202 and r.json()["status"] == "queued"  # re-read after the cached secret failed
    raw, h = _stripe({"id": "evt_r3"}, secret=STRIPE_SECRET)  # the old secret no longer verifies
    assert (await env.client.post(url, content=raw, headers=h)).status_code == 401
    assert len(reads) == 3  # first post, the re-read for evt_r2, the re-read for evt_r3 (cache had the new one)


async def test_wrong_secret_still_rejected_with_cache(env: Env) -> None:
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    raw, h = _stripe({"id": "evt_w1"})
    assert (await env.client.post(url, content=raw, headers=h)).status_code == 202
    raw, h = _stripe({"id": "evt_w2"}, secret="whsec_wrong")
    r = await env.client.post(url, content=raw, headers=h)
    assert r.status_code == 401 and r.json()["error"] == "signature_mismatch"


async def test_secret_cache_can_be_switched_off_and_misses_are_not_cached(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = _count_secret_reads(monkeypatch)
    unknown = f"/api/v1/webhooks/stripe/{uuid.uuid4()}"
    for _ in range(2):
        raw, h = _stripe({"id": "evt_u"})
        assert (await env.client.post(unknown, content=raw, headers=h)).status_code == 404
    assert len(reads) == 2
    monkeypatch.setenv("WEBHOOK_SECRET_CACHE_TTL_S", "0")
    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    for i in range(2):
        raw, h = _stripe({"id": f"evt_off{i}"})
        assert (await env.client.post(url, content=raw, headers=h)).status_code == 202
    assert len(reads) == 4


async def test_recording_processing_ms_keeps_updated_at(env: Env) -> None:
    """updated_at is the worker's claim token (DECISIONS #60): the gateway's late processing_ms write must not
    bump it through the column's onupdate, or a job that already claimed the row loses its closing write."""
    from p4desk.api.v1.webhooks import _record_processing_ms

    raw, h = _stripe({"id": "evt_pms"})
    assert (await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)).status_code == 202
    env.session.expire_all()
    row = (await env.session.execute(select(WebhookDelivery))).scalar_one()
    before = row.updated_at
    await asyncio.sleep(0.01)
    await _record_processing_ms(env.app.state.sessionmaker, row.id, 4242)
    env.session.expire_all()
    after = (await env.session.execute(select(WebhookDelivery))).scalar_one()
    assert after.processing_ms == 4242
    assert after.updated_at == before


async def test_expired_secret_cache_entries_are_purged_on_access(env: Env) -> None:
    """Decrypted secrets do not outlive their TTL in memory: a post sweeps every expired entry, not only at 4096."""
    from p4desk.db.models import Provider

    cache = env.app.state.webhook_secret_cache = {}
    stale = {(uuid.uuid4(), Provider.github): ("whsec_stale", time.monotonic() - 1) for _ in range(3)}
    cache.update(stale)
    raw, h = _stripe({"id": "evt_purge"})
    assert (await env.client.post(f"/api/v1/webhooks/stripe/{env.ws_id}", content=raw, headers=h)).status_code == 202
    assert not set(stale) & set(cache)
    assert (env.ws_id, Provider.stripe) in cache


async def test_old_secret_keeps_verifying_while_cached_after_rotation(env: Env) -> None:
    """The disclosed window (README-v2 Limitations, DESIGN §20): a cached secret that still verifies is not re-read,
    so after a rotation the OLD secret is accepted for up to WEBHOOK_SECRET_CACHE_TTL_S in a process that cached it."""
    from p4desk.db.models import Workspace

    url = f"/api/v1/webhooks/stripe/{env.ws_id}"
    raw, h = _stripe({"id": "evt_o1"})
    assert (await env.client.post(url, content=raw, headers=h)).status_code == 202  # caches the old secret
    ws = await env.session.get(Workspace, env.ws_id)
    assert ws is not None
    ws.webhook_secrets_enc = {"stripe": Fernet(env.app.state.settings.fernet_key).encrypt(b"whsec_new").decode()}
    await env.session.commit()
    raw, h = _stripe({"id": "evt_o2"})  # old secret, still cached
    r = await env.client.post(url, content=raw, headers=h)
    assert r.status_code == 202 and r.json()["status"] == "queued"
    env.app.state.webhook_secret_cache.clear()  # what the TTL does after at most 30 s
    raw, h = _stripe({"id": "evt_o3"})
    assert (await env.client.post(url, content=raw, headers=h)).status_code == 401
