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


@pytest.fixture
async def env(pg_url: str, redis_url: str, db_session: AsyncSession) -> AsyncIterator[Env]:
    key = Fernet.generate_key().decode()
    ws = await create_workspace(db_session, "acme", {"stripe": STRIPE_SECRET, "github": GH_SECRET}, key)
    await db_session.commit()
    app = create_app(Settings(database_url=pg_url, redis_url=redis_url, fernet_key=key))
    async with app.router.lifespan_context(app):
        fake = FakeArq()
        app.state.arq = fake
        await app.state.redis.flushdb()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            yield Env(app, c, ws.id, fake, db_session, app.state.redis)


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


@pytest.mark.perf
async def test_ack_latency_p95_under_50ms(env: Env) -> None:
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
    print(f"ACK_LATENCY n=50 p50={p50}ms p95={p95}ms max={ms[-1]}ms")
    assert p95 < 50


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

    real = w.insert_delivery
    calls = {"n": 0}

    async def boom(*a: Any, **k: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("db down")
        return await real(*a, **k)

    monkeypatch.setattr(w, "insert_delivery", boom)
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
