"""Healthy-delivery short-circuit: signed + no failure signal -> `healthy` in the worker, never the graph."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.agent import events
from p4desk.agent.classifiers import RulesClassifier
from p4desk.agent.nodes import extract
from p4desk.api.v1.demo_break_it import _requests
from p4desk.core.enums import Role
from p4desk.db.models import DeliveryStatus, Provider
from p4desk.db.repositories import get_delivery, insert_delivery, set_delivery_status
from p4desk.db.session import make_engine, make_sessionmaker
from p4desk.worker.arq_worker import triage_delivery
from p4desk.worker.healthy import failure_signals
from tests._api import ApiEnv, api_env, bearer, make_user, make_ws, settings

HEALTHY: dict[str, Any] = {
    "signature_valid": True,
    "signature_reason": "ok",
    "http_status": 202,
    "headers": {"stripe-signature": "<present>", "user-agent": "Stripe/1.0", "content-type": "application/json"},
    "payload": {"id": "evt_ok", "type": "invoice.paid", "data": {"object": {"id": "in_1"}}},
}

# (name of the signal, overrides applied to HEALTHY)
SIGNALS: list[tuple[str, dict[str, Any]]] = [
    ("signature_invalid", {"signature_valid": False, "signature_reason": "signature_mismatch"}),
    ("signature_invalid", {"signature_reason": "timestamp_too_old"}),
    ("upstream_status_error", {"payload": {"id": "e", "simulated_response_status": 500}}),
    ("upstream_status_error", {"payload": {"id": "e", "simulated_response_status": 429}}),
    ("upstream_status_error", {"http_status": 401}),
    ("simulated_status_unparseable", {"payload": {"id": "e", "simulated_response_status": "boom"}}),
    ("payload_error", {"payload": {"id": "e", "error": {"code": "resource_missing"}}}),
    ("payload_error", {"payload": {"id": "e", "message": "Resource not accessible by integration"}}),
    ("payload_errors", {"payload": {"id": "e", "errors": [{"message": "Bad credentials"}]}}),
    ("payload_detail", {"payload": {"id": "e", "detail": "Internal Server Error"}}),
    ("payload_error_description", {"payload": {"id": "e", "error_description": "invalid_grant"}}),
    ("payload_status_error", {"payload": {"id": "e", "status": 500, "detail": "Internal Server Error"}}),
    ("payload_status_error", {"payload": {"id": "e", "status_code": 404}}),
    ("retry_after", {"headers": {"Retry-After": "30"}}),
    ("rate_limit_exhausted", {"headers": {"x-ratelimit-remaining": "0"}}),
    ("missing_oauth_scope", {"headers": {"x-accepted-oauth-scopes": "repo", "x-oauth-scopes": "read:org"}}),
    ("endpoint_url", {"payload": {"id": "e", "endpoint_url": "https://expired.badssl.com/"}}),
    ("payload_not_object", {"payload": ["not", "an", "object"]}),
]


def test_healthy_delivery_has_no_signal() -> None:
    assert failure_signals(**HEALTHY) == []
    # a business "failure" event delivered correctly is not an integration failure
    assert failure_signals(**{**HEALTHY, "payload": {"id": "e", "type": "invoice.payment_failed"}}) == []
    assert failure_signals(**{**HEALTHY, "signature_reason": None}) == []
    # empty or non-failure values of the newer signals stay healthy (a resource's own string status, a 2xx code)
    quiet = {"id": "e", "errors": [], "detail": "", "status": "succeeded", "status_code": 200}
    assert failure_signals(**{**HEALTHY, "payload": quiet}) == []
    assert failure_signals(**{**HEALTHY, "payload": {"id": "e", "status": True}}) == []  # a bool is not a status


@pytest.mark.parametrize(("signal", "override"), SIGNALS)
def test_each_failure_signal_is_detected(signal: str, override: dict[str, Any]) -> None:
    assert signal in failure_signals(**{**HEALTHY, **override})


@pytest.mark.parametrize(
    "scenario",
    ["invalid_stripe_secret", "github_missing_repo_scope", "rate_limit_429_burst", "expired_tls_certificate"],
)
def test_every_break_it_scenario_still_goes_to_triage(scenario: str) -> None:
    planned = _requests(scenario, {Provider.stripe: "whsec_demo", Provider.github: "gh_demo"})
    for _provider, raw, headers in planned:
        valid = scenario != "invalid_stripe_secret"
        sig = failure_signals(
            signature_valid=valid,
            signature_reason="ok" if valid else "signature_mismatch",
            http_status=202 if valid else 401,
            headers={k.lower(): v for k, v in headers.items()},
            payload=json.loads(raw),
        )
        assert sig, scenario


# ---------- DB-backed: worker job and API ----------


async def _row(s: AsyncSession, **fields: Any) -> uuid.UUID:
    ws = await make_ws(s)
    f = {**HEALTHY, **fields}
    d = await insert_delivery(
        s,
        workspace_id=ws,
        provider=Provider.stripe,
        external_delivery_id=f"evt_{uuid.uuid4().hex}",
        signature_valid=f["signature_valid"],
        signature_reason=f["signature_reason"],
        headers=f["headers"],
        payload=f["payload"],
        http_status=f["http_status"],
    )
    assert d is not None
    await s.commit()
    return d.id


async def test_what_is_called_healthy_is_what_the_rules_would_escalate_needs_human_low(
    db_session: AsyncSession,
) -> None:
    """Without the short-circuit such a delivery ends needs_human/low (the false escalation it removes)."""
    did = await _row(db_session)
    facts = (await extract({"delivery_id": str(did)}, session=db_session))["facts"]  # type: ignore[typeddict-item]
    verdict = await RulesClassifier().classify({"facts": facts, "diagnostics": {}})  # type: ignore[typeddict-item]
    assert (verdict["root_cause"], verdict["confidence"]) == ("needs_human", "low")


class Runner:
    def __init__(self) -> None:
        self.calls: list[uuid.UUID] = []

    async def __call__(self, delivery_id: uuid.UUID, correlation_id: str | None = None) -> DeliveryStatus:
        self.calls.append(delivery_id)
        return DeliveryStatus.escalated


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    r = Redis.from_url(redis_url)
    yield r
    await r.aclose()


@pytest.fixture
async def ctx(pg_url: str, redis: Redis, db_session: AsyncSession) -> AsyncIterator[dict[str, Any]]:
    engine = make_engine(pg_url)
    yield {"sessionmaker": make_sessionmaker(engine), "run_triage": Runner(), "job_try": 1, "redis": redis}
    await engine.dispose()


async def _status(s: AsyncSession, did: uuid.UUID) -> DeliveryStatus:
    s.expire_all()
    d = await get_delivery(s, did)
    assert d is not None
    return d.status


async def test_healthy_delivery_is_short_circuited_without_the_graph(
    ctx: dict[str, Any], db_session: AsyncSession, redis: Redis
) -> None:
    did = await _row(db_session)
    assert await triage_delivery(ctx, str(did)) == "healthy"
    assert ctx["run_triage"].calls == []  # no graph: no Claude, no tools, no retrieval
    assert await _status(db_session, did) is DeliveryStatus.healthy
    trace = await events.history(redis, str(did))
    assert [e["node"] for e in trace] == ["healthy_check", "finalize"]
    assert trace[-1]["summary"] == "status=healthy"
    # a leftover/duplicate job never re-triages it
    assert await triage_delivery(ctx, str(did)) == "healthy"
    assert ctx["run_triage"].calls == []


@pytest.mark.parametrize(("signal", "override"), SIGNALS[:-1])  # JSONB stores a list too, but the gateway never does
async def test_each_failure_signal_goes_through_triage(
    signal: str, override: dict[str, Any], ctx: dict[str, Any], db_session: AsyncSession
) -> None:
    did = await _row(db_session, **override)
    assert await triage_delivery(ctx, str(did)) == "escalated"
    assert ctx["run_triage"].calls == [did]


async def test_short_circuit_can_be_switched_off(
    ctx: dict[str, Any], db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEALTHY_SHORT_CIRCUIT", "0")
    did = await _row(db_session)
    assert await triage_delivery(ctx, str(did)) == "escalated"
    assert ctx["run_triage"].calls == [did]


async def test_only_a_queued_row_is_short_circuited(ctx: dict[str, Any], db_session: AsyncSession) -> None:
    """A row that already entered triage (retry, reconciler) keeps going through it."""
    did = await _row(db_session)
    await set_delivery_status(db_session, did, DeliveryStatus.triaging)
    await db_session.commit()
    assert await triage_delivery(ctx, str(did)) == "escalated"
    assert ctx["run_triage"].calls == [did]


@pytest.fixture
async def env(pg_url: str, redis_url: str, pg_url_psycopg: str, db_session: AsyncSession) -> AsyncIterator[ApiEnv]:
    async for e in api_env(settings(pg_url, redis_url, pg_url_psycopg)):
        yield e


async def test_inbox_hides_healthy_deliveries_unless_asked(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    viewer = await make_user(db_session, ws, Role.viewer)
    ids: dict[DeliveryStatus, uuid.UUID] = {}
    for status in (DeliveryStatus.healthy, DeliveryStatus.escalated, DeliveryStatus.awaiting_approval):
        d = await insert_delivery(
            db_session,
            workspace_id=ws,
            provider=Provider.stripe,
            external_delivery_id=f"evt_{uuid.uuid4().hex}",
            signature_valid=True,
            signature_reason="ok",
            headers={},
            payload={"id": "e"},
            http_status=202,
        )
        assert d is not None
        await set_delivery_status(db_session, d.id, status)
        ids[status] = d.id
    await db_session.commit()

    async def listed(query: str = "") -> set[str]:
        r = await env.client.get(f"/api/v1/incidents{query}", headers=bearer(viewer))
        assert r.status_code == 200
        return {i["id"] for i in r.json()["items"]}

    assert await listed() == {str(ids[DeliveryStatus.escalated]), str(ids[DeliveryStatus.awaiting_approval])}
    assert await listed("?status=healthy") == {str(ids[DeliveryStatus.healthy])}
    assert await listed("?include_healthy=true") == {str(i) for i in ids.values()}
    detail = await env.client.get(f"/api/v1/incidents/{ids[DeliveryStatus.healthy]}", headers=bearer(viewer))
    assert detail.status_code == 200 and detail.json()["delivery"]["status"] == "healthy"


async def test_sse_of_a_healthy_delivery_ends(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    viewer = await make_user(db_session, ws, Role.viewer)
    d = await insert_delivery(
        db_session,
        workspace_id=ws,
        provider=Provider.stripe,
        external_delivery_id=f"evt_{uuid.uuid4().hex}",
        signature_valid=True,
        signature_reason="ok",
        headers={},
        payload={"id": "e"},
        http_status=202,
    )
    assert d is not None
    await set_delivery_status(db_session, d.id, DeliveryStatus.healthy)
    await db_session.commit()
    async with asyncio.timeout(5):  # no history, terminal status: ends at once
        async with env.client.stream("GET", f"/api/v1/incidents/{d.id}/stream", headers=bearer(viewer)) as r:
            assert r.status_code == 200
            _ = [c async for c in r.aiter_text()]
