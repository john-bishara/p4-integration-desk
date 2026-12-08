"""Regression tests for the v2 security review fixes (docs/THREAT_MODEL.md §9, v2 table). One block per finding."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from cryptography.fernet import Fernet
from fastapi import FastAPI
from langgraph.checkpoint.memory import InMemorySaver
from redis.asyncio import Redis
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.agent.causes import MAX_REPLY_CHARS, check_reply, evidence_is_quoted, verify_evidence
from p4desk.agent.classifiers import CLASSIFIED_BY, ClaudeClassifier, RulesClassifier, UnsignedUsesRules
from p4desk.agent.confidence_gate import CLAUDE, gate_decision
from p4desk.agent.graph import GraphDeps, build_graph
from p4desk.agent.mcp_client import DiagnosticsClient, InProcessDiagnostics
from p4desk.agent.spend import CostGuard, MeteredClient, SpendLedger, worst_case_call_usd
from p4desk.api.main import create_app
from p4desk.core.config import Settings
from p4desk.core.enums import Role
from p4desk.core.masking import is_sensitive_header_name
from p4desk.core.security import is_blocked_ip, issue_token, sign_github, sign_stripe
from p4desk.db.models import DeliveryStatus, IncidentResolution, Provider, WebhookDelivery
from p4desk.db.repositories import create_workspace, insert_delivery, purge_unsigned, upsert_resolution
from p4desk.mcp_servers import net_probe_server as nps
from p4desk.mcp_servers.provider_inspector_server import HEADER_ALLOWLIST
from p4desk.rag.embedder import FakeEmbedder
from tests._api import JWT_SECRET, PASSWORD, ApiEnv, api_env, bearer, make_user, make_ws, settings
from tests._triage import make_delivery

STRIPE_SECRET = "whsec_sec_test"
GH_SECRET = "gh_sec_test"
BACKEND = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- gateway fixtures


@dataclass
class FakeArq:
    calls: list[tuple[str, tuple[Any, ...], dict[str, Any]]]
    fail: int = 0

    async def enqueue_job(self, name: str, *args: Any, **kwargs: Any) -> object:
        if self.fail > 0:
            self.fail -= 1
            raise ConnectionError("redis down")
        self.calls.append((name, args, kwargs))
        return object()


@dataclass
class Gw:
    app: FastAPI
    client: httpx.AsyncClient
    ws_id: uuid.UUID
    arq: FakeArq
    session: AsyncSession


async def _gateway(pg_url: str, redis_url: str, s: AsyncSession, **overrides: Any) -> AsyncIterator[Gw]:
    key = Fernet.generate_key().decode()
    ws = await create_workspace(s, "sec", {"stripe": STRIPE_SECRET, "github": GH_SECRET}, key)
    await s.commit()
    app = create_app(Settings(database_url=pg_url, redis_url=redis_url, fernet_key=key, **overrides))
    async with app.router.lifespan_context(app):
        fake = FakeArq([])
        app.state.arq = fake
        await app.state.redis.flushdb()
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            yield Gw(app, c, ws.id, fake, s)


@pytest.fixture
async def gw(pg_url: str, redis_url: str, db_session: AsyncSession) -> AsyncIterator[Gw]:
    async for g in _gateway(pg_url, redis_url, db_session):
        yield g


def _gh(body: dict[str, Any] | bytes, delivery: str, secret: str = GH_SECRET) -> tuple[bytes, dict[str, str]]:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return raw, {"X-Hub-Signature-256": sign_github(raw, secret), "X-GitHub-Delivery": delivery}


def _stripe(body: dict[str, Any] | bytes, secret: str = STRIPE_SECRET) -> tuple[bytes, dict[str, str]]:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    return raw, {"Stripe-Signature": sign_stripe(raw, secret, int(time.time()))}


async def _rows(s: AsyncSession) -> list[WebhookDelivery]:
    s.expire_all()
    return list((await s.execute(select(WebhookDelivery).order_by(WebhookDelivery.created_at))).scalars())


# ---------------------------------------------------------------- I-7: provider in the dedup key


async def test_same_external_id_from_two_providers_is_two_deliveries(gw: Gw) -> None:
    raw, h = _gh({"action": "opened"}, "evt_shared_1")
    assert (await gw.client.post(f"/api/v1/webhooks/github/{gw.ws_id}", content=raw, headers=h)).status_code == 202
    raw, h = _stripe({"id": "evt_shared_1", "type": "invoice.paid"})
    r = await gw.client.post(f"/api/v1/webhooks/stripe/{gw.ws_id}", content=raw, headers=h)
    assert r.status_code == 202 and r.json()["status"] == "queued"  # was a silent "duplicate" before migration 0005
    assert sorted(d.provider.value for d in await _rows(gw.session)) == ["github", "stripe"]


async def test_unique_constraint_includes_the_provider(db_session: AsyncSession) -> None:
    cols = (
        await db_session.execute(
            text(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'webhook_deliveries'::regclass AND contype = 'u'"
            )
        )
    ).scalars()
    assert list(cols) == ["UNIQUE (workspace_id, provider, external_delivery_id)"]


# ---------------------------------------------------------------- L-2 / M-1: GitHub body replay


async def test_same_github_body_under_a_new_delivery_id_is_a_duplicate(gw: Gw) -> None:
    url = f"/api/v1/webhooks/github/{gw.ws_id}"
    body = {"action": "completed", "error": "x"}
    first = await gw.client.post(url, content=_gh(body, "d-1")[0], headers=_gh(body, "d-1")[1])
    assert first.json()["status"] == "queued"
    for fresh in ("d-2", "d-3"):  # a captured body replayed with fresh, unsigned delivery ids
        raw, h = _gh(body, fresh)
        r = await gw.client.post(url, content=raw, headers=h)
        assert r.status_code == 202 and r.json() == {"status": "duplicate"}
    assert len(await _rows(gw.session)) == 1 and len(gw.arq.calls) == 1
    raw, h = _gh({"action": "completed", "error": "y"}, "d-4")  # a different body is a new delivery
    assert (await gw.client.post(url, content=raw, headers=h)).json()["status"] == "queued"


async def test_same_github_delivery_id_is_still_answered_by_the_id_dedup(gw: Gw) -> None:
    url = f"/api/v1/webhooks/github/{gw.ws_id}"
    raw, h = _gh({"action": "opened"}, "same-id")
    assert (await gw.client.post(url, content=raw, headers=h)).json()["status"] == "queued"
    await gw.app.state.redis.delete(f"dedup:{gw.ws_id}:github:same-id")  # only the body key is left
    r = await gw.client.post(url, content=raw, headers=h)
    assert r.json() == {"status": "duplicate"} and len(await _rows(gw.session)) == 1


async def test_unsigned_github_body_never_claims_the_body_hash(gw: Gw) -> None:
    url = f"/api/v1/webhooks/github/{gw.ws_id}"
    body = {"action": "opened", "n": 1}
    raw, h = _gh(body, "forged", secret="wrong")
    assert (await gw.client.post(url, content=raw, headers=h)).status_code == 401
    raw, h = _gh(body, "real")
    assert (await gw.client.post(url, content=raw, headers=h)).json()["status"] == "queued"


async def test_failed_enqueue_releases_the_body_key(gw: Gw) -> None:
    url = f"/api/v1/webhooks/github/{gw.ws_id}"
    gw.arq.fail = 1
    raw, h = _gh({"action": "opened", "n": 2}, "retry-me")
    assert (await gw.client.post(url, content=raw, headers=h)).status_code == 503
    raw, h = _gh({"action": "opened", "n": 2}, "retry-me-new-id")  # GitHub may retry under another id
    assert (await gw.client.post(url, content=raw, headers=h)).json()["status"] == "queued"


async def test_github_body_dedupe_can_be_switched_off(gw: Gw, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GITHUB_BODY_DEDUPE", "0")
    url = f"/api/v1/webhooks/github/{gw.ws_id}"
    for delivery in ("off-1", "off-2"):
        raw, h = _gh({"action": "opened", "n": 3}, delivery)
        assert (await gw.client.post(url, content=raw, headers=h)).json()["status"] == "queued"


async def test_stripe_bodies_are_not_body_deduped(gw: Gw) -> None:
    """Stripe signs its event id and a timestamp: a different id is a different event even with the same body."""
    url = f"/api/v1/webhooks/stripe/{gw.ws_id}"
    for evt in ("evt_a1", "evt_a2"):
        raw, h = _stripe({"id": evt})
        assert (await gw.client.post(url, content=raw, headers=h)).json()["status"] == "queued"


# ---------------------------------------------------------------- L-7: credential headers redacted at storage


def test_sensitive_header_names() -> None:
    for name in ("x-api-key", "proxy-authorization", "x-auth-token", "X-Amz-Security-Token", "x-session-id"):
        assert is_sensitive_header_name(name), name
    for name in ("user-agent", "content-type", "x-github-delivery", "idempotency-key", "x-request-id", "author"):
        assert not is_sensitive_header_name(name), name
    assert [h for h in HEADER_ALLOWLIST if is_sensitive_header_name(h)] == []  # scopes etc. stay evidence


async def test_credential_headers_are_redacted_at_storage(gw: Gw) -> None:
    raw, h = _stripe({"id": "evt_hdr"})
    extra = {
        "X-Api-Key": "k-123",
        "Proxy-Authorization": "Basic abc",
        "X-Custom-Token": "t-456",
        "X-OAuth-Scopes": "repo",
        "X-Accepted-OAuth-Scopes": "repo, admin:org",
    }
    r = await gw.client.post(f"/api/v1/webhooks/stripe/{gw.ws_id}", content=raw, headers={**h, **extra})
    assert r.status_code == 202
    (row,) = await _rows(gw.session)
    assert row.headers["x-api-key"] == "<redacted>"
    assert row.headers["proxy-authorization"] == "<redacted>"
    assert row.headers["x-custom-token"] == "<redacted>"
    assert row.headers["x-oauth-scopes"] == "repo" and row.headers["x-accepted-oauth-scopes"] == "repo, admin:org"
    assert row.headers["stripe-signature"] == "<present>"


# ---------------------------------------------------------------- M-2: unsigned bodies


async def test_unsigned_body_over_8_kb_is_stored_cut_with_a_note(gw: Gw) -> None:
    big = {"id": "evt_big", "blob": "a" * 20_000, "card": "4242 4242 4242 4242"}
    raw, h = _stripe(big, secret="wrong")
    r = await gw.client.post(f"/api/v1/webhooks/stripe/{gw.ws_id}", content=raw, headers=h)
    assert r.status_code == 401
    (row,) = await _rows(gw.session)
    assert row.signature_valid is False
    assert row.payload["p4_truncated"] is True and row.payload["p4_original_bytes"] == len(raw)
    assert "cut" in row.payload["p4_note"]
    assert len(row.payload["head"]) <= 8192 and "blob" in row.payload["head"]
    stored = await gw.session.scalar(text("SELECT pg_column_size(payload) FROM webhook_deliveries"))
    assert stored is not None and stored < 10_000


async def test_small_unsigned_and_large_signed_bodies_are_kept_whole(gw: Gw) -> None:
    raw, h = _stripe({"id": "evt_small", "error": "x"}, secret="wrong")
    await gw.client.post(f"/api/v1/webhooks/stripe/{gw.ws_id}", content=raw, headers=h)
    raw, h = _stripe({"id": "evt_large_signed", "blob": "b" * 20_000})
    assert (await gw.client.post(f"/api/v1/webhooks/stripe/{gw.ws_id}", content=raw, headers=h)).status_code == 202
    by_id = {d.payload.get("id"): d for d in await _rows(gw.session)}
    assert by_id["evt_small"].payload == {"id": "evt_small", "error": "x"}
    assert len(by_id["evt_large_signed"].payload["blob"]) == 20_000


async def test_unsigned_deliveries_never_reach_the_wrapped_classifier() -> None:
    class Boom:
        async def classify(self, state: Any) -> dict[str, Any]:
            raise AssertionError("an unsigned delivery reached the LLM classifier")

    verdict = await UnsignedUsesRules(Boom()).classify(
        {"facts": {"signature_valid": False, "signature_reason": "signature_mismatch"}}
    )
    assert verdict["root_cause"] == "signature_mismatch" and CLASSIFIED_BY not in verdict


async def _old_delivery(s: AsyncSession, ws: uuid.UUID, *, valid: bool, status: DeliveryStatus, age_days: float) -> Any:
    d = await insert_delivery(
        s,
        workspace_id=ws,
        provider=Provider.stripe,
        external_delivery_id=f"ret_{uuid.uuid4().hex}",
        signature_valid=valid,
        signature_reason="ok" if valid else "signature_mismatch",
        headers={},
        payload={"id": "x"},
        http_status=202 if valid else 401,
        status=status,
    )
    assert d is not None
    when = datetime.now(UTC) - timedelta(days=age_days)
    await s.execute(update(WebhookDelivery).where(WebhookDelivery.id == d.id).values(created_at=when))
    await s.commit()
    return d.id


async def test_retention_purges_old_and_excess_unsigned_rows_only(db_session: AsyncSession) -> None:
    ws = (await create_workspace(db_session, "ret", {}, Fernet.generate_key().decode())).id
    await db_session.commit()
    old_bad = await _old_delivery(db_session, ws, valid=False, status=DeliveryStatus.escalated, age_days=10)
    await upsert_resolution(db_session, old_bad, root_cause_code="signature_mismatch", confidence=0.9)
    await db_session.commit()
    old_good = await _old_delivery(db_session, ws, valid=True, status=DeliveryStatus.escalated, age_days=10)
    old_pending = await _old_delivery(db_session, ws, valid=False, status=DeliveryStatus.awaiting_approval, age_days=10)
    recent = [
        await _old_delivery(db_session, ws, valid=False, status=DeliveryStatus.escalated, age_days=n / 10)
        for n in range(1, 4)
    ]
    n = await purge_unsigned(db_session, older_than=datetime.now(UTC) - timedelta(days=7), keep_newest=2)
    left = set((await db_session.execute(select(WebhookDelivery.id))).scalars())
    assert n == 2  # the old unsigned row and the oldest of the three recent ones (past the newest 2)
    assert left == {old_good, old_pending, recent[0], recent[1]}
    assert (await db_session.scalar(select(func.count()).select_from(IncidentResolution))) == 0


async def test_retention_job_reads_its_settings(db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch) -> None:
    from p4desk.core import config
    from p4desk.worker import arq_worker

    ws = (await create_workspace(db_session, "ret2", {}, Fernet.generate_key().decode())).id
    await db_session.commit()
    old = await _old_delivery(db_session, ws, valid=False, status=DeliveryStatus.failed, age_days=3)
    monkeypatch.setattr(
        config, "get_settings", lambda: Settings(unsigned_retention_days=1, unsigned_retention_max_rows=0)
    )
    monkeypatch.setattr(arq_worker, "get_settings", config.get_settings)
    bind = db_session.bind
    sm = async_sessionmaker(bind, expire_on_commit=False)
    assert await arq_worker.purge_unsigned_deliveries({"sessionmaker": sm}) == 1
    assert (await db_session.get(WebhookDelivery, old, populate_existing=True)) is None


# ---------------------------------------------------------------- M-1: spend cap and call limit on live triage


class _Usage(SimpleNamespace):
    pass


class FakeClaudeClient:
    """Answers every call with a submit_diagnosis tool_use and a fixed usage; counts calls."""

    def __init__(self, input_tokens: int = 1000, output_tokens: int = 200) -> None:
        self.calls = 0
        self.usage = _Usage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_input_tokens=0,
            cache_read_input_tokens=0,
        )
        self.messages = self

    async def create(self, **kwargs: Any) -> Any:
        self.calls += 1
        block = SimpleNamespace(
            type="tool_use",
            name="submit_diagnosis",
            input={
                "root_cause": "rate_limited",
                "confidence": "high",
                "evidence": [{"tool": "delivery", "fact": "upstream status is 429"}],
                "customer_reply": "Please retry after the Retry-After interval.",
                "escalation_note": "",
            },
        )
        return SimpleNamespace(stop_reason="tool_use", content=[block], usage=self.usage)


def _state(ws: uuid.UUID | None, provider: str = "stripe") -> dict[str, Any]:
    return {
        "delivery_id": str(uuid.uuid4()),
        "workspace_id": str(ws) if ws else None,
        "facts": {"provider": provider, "signature_valid": True, "upstream_status": 429},
        "diagnostics": {},
        "citations": [],
    }


@pytest.fixture
async def ledger_env(_migrated: str, redis_url: str) -> AsyncIterator[tuple[async_sessionmaker[AsyncSession], Redis]]:
    from p4desk.db.session import make_engine, make_sessionmaker

    engine = make_engine(_migrated)
    sm = make_sessionmaker(engine)
    redis = Redis.from_url(redis_url)
    async with sm() as s:
        await s.execute(text("DELETE FROM llm_spend"))
        await s.commit()
    await redis.flushdb()
    try:
        yield sm, redis
    finally:
        async with sm() as s:
            await s.execute(text("DELETE FROM llm_spend"))
            await s.commit()
        await redis.aclose()
        await engine.dispose()


def _guard(sm: Any, redis: Redis, client: Any, *, cap: float = 5.0, ws_cap: float = 5.0, rate: int = 100) -> CostGuard:
    claude = ClaudeClassifier(MeteredClient(client), "claude-sonnet-5-5")
    return CostGuard(claude, SpendLedger(sm, cap, ws_cap), redis, rate_limit=rate, rate_window_s=60)


async def test_live_triage_reserves_and_settles_to_the_metered_cost(ledger_env: Any) -> None:
    sm, redis = ledger_env
    client = FakeClaudeClient(input_tokens=1000, output_tokens=200)
    guard = _guard(sm, redis, client)
    ws = uuid.uuid4()
    verdict = await guard.classify(_state(ws))
    assert verdict[CLASSIFIED_BY] == CLAUDE and client.calls == 1
    expected = Decimal("0.004000")  # 1000 x $2/MTok + 200 x $10/MTok
    ledger = SpendLedger(sm, 5, 5)
    assert await ledger.spent("global") == expected and await ledger.spent(f"ws:{ws}") == expected


async def test_over_the_daily_cap_goes_to_a_human_without_a_call(ledger_env: Any) -> None:
    sm, redis = ledger_env
    client = FakeClaudeClient()
    request = ClaudeClassifier(client, "claude-sonnet-5-5").request(_state(uuid.uuid4()))
    one_run = 3 * worst_case_call_usd(request)
    guard = _guard(sm, redis, client, cap=one_run * 1.5)  # room for one worst-case reservation, not two
    assert (await guard.classify(_state(uuid.uuid4())))[CLASSIFIED_BY] == CLAUDE
    async with sm() as s:
        await s.execute(text("UPDATE llm_spend SET spent_usd = :v"), {"v": Decimal(str(round(one_run, 6)))})
        await s.commit()
    verdict = await guard.classify(_state(uuid.uuid4()))
    assert client.calls == 1 and guard.last_refusal == "daily LLM spend cap reached"
    assert verdict["root_cause"] == "needs_human" and CLASSIFIED_BY not in verdict
    assert "rate_limited" in verdict["escalation_note"]  # what the rules would have said, for the human
    assert gate_decision(verdict, 0.0, facts={}).route == "escalate"


async def test_per_workspace_cap_leaves_other_workspaces_alone(ledger_env: Any) -> None:
    sm, redis = ledger_env
    client = FakeClaudeClient()
    one_run = 3 * worst_case_call_usd(ClaudeClassifier(client, "claude-sonnet-5-5").request(_state(uuid.uuid4())))
    guard = _guard(sm, redis, client, ws_cap=one_run * 1.1)
    noisy, quiet = uuid.uuid4(), uuid.uuid4()
    async with sm() as s:  # the noisy workspace already used its whole allowance today
        await s.execute(
            text("INSERT INTO llm_spend (day, scope, spent_usd, calls) VALUES (:d, :s, :v, 1)"),
            {"d": datetime.now(UTC).date(), "s": f"ws:{noisy}", "v": Decimal(str(round(one_run, 6)))},
        )
        await s.commit()
    assert (await guard.classify(_state(noisy)))["root_cause"] == "needs_human"
    assert (await guard.classify(_state(quiet)))[CLASSIFIED_BY] == CLAUDE
    assert client.calls == 1


async def test_claude_calls_are_rate_limited_per_workspace_and_provider(ledger_env: Any) -> None:
    sm, redis = ledger_env
    client = FakeClaudeClient()
    guard = _guard(sm, redis, client, rate=2)
    ws = uuid.uuid4()
    results = [await guard.classify(_state(ws, "github")) for _ in range(3)]
    assert [CLASSIFIED_BY in r for r in results] == [True, True, False]
    assert guard.last_refusal is not None and "rate limit" in guard.last_refusal
    assert CLASSIFIED_BY in await guard.classify(_state(ws, "stripe"))  # another provider has its own window
    assert client.calls == 3


async def test_cost_guard_fails_closed_without_its_stores(ledger_env: Any) -> None:
    sm, redis = ledger_env
    client = FakeClaudeClient()
    dead = Redis.from_url("redis://127.0.0.1:1/0", socket_connect_timeout=1)
    try:
        assert (await _guard(sm, dead, client).classify(_state(uuid.uuid4())))["root_cause"] == "needs_human"
    finally:
        await dead.aclose()

    class DeadLedger(SpendLedger):
        async def reserve(self, *a: Any, **k: Any) -> Any:
            raise ConnectionError("db down")

    guard = CostGuard(
        ClaudeClassifier(client, "claude-sonnet-5-5"), DeadLedger(sm, 5, 5), redis, rate_limit=10, rate_window_s=60
    )
    assert (await guard.classify(_state(uuid.uuid4())))["root_cause"] == "needs_human"
    assert (await guard.classify(_state(None)))["root_cause"] == "needs_human"  # no workspace: nothing to charge
    assert client.calls == 0


async def test_unpriced_model_is_never_called_and_goes_to_a_human(ledger_env: Any) -> None:
    """Branch review M-A: prices are keyed by model id. A model with no price row (a dearer one, say) would make
    the caps bite late or never, so CostGuard refuses it before any store is touched: no call, needs_human."""
    sm, redis = ledger_env
    client = FakeClaudeClient()
    guard = CostGuard(
        ClaudeClassifier(MeteredClient(client), "claude-opus-unpriced"),
        SpendLedger(sm, 5, 5),
        redis,
        rate_limit=10,
        rate_window_s=60,
    )
    verdict = await guard.classify(_state(uuid.uuid4()))
    assert client.calls == 0 and verdict["root_cause"] == "needs_human" and CLASSIFIED_BY not in verdict
    assert guard.last_refusal is not None and "no price" in guard.last_refusal
    assert await SpendLedger(sm, 5, 5).spent("global") == 0
    assert gate_decision(verdict, 0.0, facts={}).route == "escalate"


def test_prices_are_keyed_by_model() -> None:
    from p4desk.agent.spend import PRICES, UnpricedModel, priced, usage_cost_usd

    assert priced("claude-sonnet-5-5") and not priced("claude-opus-unpriced") and not priced("")
    assert Settings().anthropic_model in PRICES  # the shipped default is priced
    request = {"model": "claude-sonnet-5-5", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    assert worst_case_call_usd(request) > 0
    with pytest.raises(UnpricedModel):
        worst_case_call_usd({**request, "model": "claude-opus-unpriced"})
    usage = type("U", (), {"input_tokens": 1000, "output_tokens": 200})()
    assert usage_cost_usd(usage, "claude-sonnet-5-5") == pytest.approx(0.004)
    with pytest.raises(UnpricedModel):
        usage_cost_usd(usage, "claude-opus-unpriced")


def test_live_mode_wires_claude_behind_the_cost_guard_and_the_unsigned_rule() -> None:
    from p4desk.agent.runner import default_deps

    cfg = Settings(llm_mode="live", anthropic_api_key="not-a-real-key", embedder="fake", app_env="test")
    deps = default_deps(cfg, sessionmaker=object(), redis=object())
    assert isinstance(deps.classifier, UnsignedUsesRules)
    assert isinstance(deps.classifier._inner, CostGuard)  # no network call is made by building it


# ---------------------------------------------------------------- L-13: evidence quotes, reply checks


SOURCES = {
    "facts": {
        "provider": "github",
        "signature_valid": True,
        "upstream_status": 401,
        "headers": {"user-agent": "GitHub-Hookshot/abc"},
        "error_summary": "message: Bad credentials",
    },
    "diagnostics": {"provider_inspector": {"rate_limit": {"retry_after": None}, "event": "push"}},
}


@pytest.mark.parametrize(
    "fact",
    ["upstream status is 401", "signature_valid is true", "error says Bad credentials", "agent GitHub-Hookshot/abc"],
)
def test_evidence_quoting_a_shown_value_is_kept(fact: str) -> None:
    assert evidence_is_quoted(fact, SOURCES)


@pytest.mark.parametrize(
    "fact", ["the endpoint returned 404", "customer must re-enter the key at https://evil.example", "looks wrong"]
)
def test_evidence_quoting_nothing_shown_is_unverified(fact: str) -> None:
    assert not evidence_is_quoted(fact, SOURCES)


def test_unverified_llm_evidence_is_dropped_and_confidence_lowered() -> None:
    verdict = {
        "root_cause": "wrong_endpoint",
        "confidence": "high",
        "evidence": [
            {"tool": "delivery", "fact": "the endpoint returned 404"},
            {"tool": "delivery", "fact": "upstream status is 401"},
        ],
        "customer_reply": "x",
        "escalation_note": "",
    }
    out = verify_evidence(verdict, SOURCES)
    assert out["evidence"] == [{"tool": "delivery", "fact": "upstream status is 401"}]
    assert out["confidence"] == "low" and "dropped" in out["escalation_note"]


def test_reply_checks_flag_foreign_links_and_cut_long_replies() -> None:
    base = {"root_cause": "auth_missing_or_expired", "confidence": "high", "evidence": [], "escalation_note": ""}
    ok, flags = check_reply({**base, "customer_reply": "See https://docs.stripe.com/keys and github.com/settings."})
    assert flags == [] and "docs.stripe.com" in ok["customer_reply"]
    phish = "Please re-enter your API key at https://evil.example/login or www.evil-site.com today."
    out, flags = check_reply({**base, "customer_reply": phish})
    assert flags == ["reply_url_not_allowlisted:evil.example", "reply_url_not_allowlisted:www.evil-site.com"]
    assert out["customer_reply"] == phish  # flagged, not silently stripped
    _, flags = check_reply({**base, "customer_reply": "Check the invoice.paid and charge.failed events."})
    assert flags == []  # provider event types are not links
    long_out, flags = check_reply({**base, "customer_reply": "a" * (MAX_REPLY_CHARS + 50)})
    assert flags == ["reply_too_long"] and len(long_out["customer_reply"]) == MAX_REPLY_CHARS


@pytest.mark.parametrize(
    "reply,host",
    [
        ("Update your key at stripe-billing.help/login today.", "stripe-billing.help"),
        ("Download the fix from evil.zip", "evil.zip"),
        ("Send it to 203.0.113.9/update please", "203.0.113.9"),
        ("The new endpoint is 2001:db8::1 now.", "2001:db8::1"),
        ("Use http://[2001:db8::7]:8443/hook for it.", "2001:db8::7"),
        ("Go to evil[.]com and sign in.", "evil.com"),
        ("Go to evil(.)com and sign in.", "evil.com"),
        ("Go to evil[dot]com and sign in.", "evil.com"),
        ("Open hxxp://phish.example.net/x now.", "phish.example.net"),
        ("Open hxxps://stripe.com.evil.co/x now.", "stripe.com.evil.co"),
        ("See notstripe.com for details.", "notstripe.com"),
        ("See stripe.com.evil.co for details.", "stripe.com.evil.co"),
        ("Log in at https://stripe.com@evil.co/keys", "evil.co"),
        ("Log in at https://evil.co\\@stripe.com/keys", "evil.co"),
        ("Mail your key to billing@stripe-support.help.", "stripe-support.help"),
        ("Visit http://198.51.100.4:8080/x", "198.51.100.4"),
        ("Open //evil.com/login now", "evil.com"),
        ("Run ssh://evil.com/x now", "evil.com"),
        ("Fetch ftps://evil.zip/x now", "evil.zip"),
        ("Open http:/evil.com/x now", "evil.com"),
        ("update it here:evil.com today", "evil.com"),
        ("Get it from update.java today", "update.java"),  # java, data, id are top-level domains: still links
        ("Read payload.data now", "payload.data"),
    ],
)
def test_reply_check_finds_bare_hosts_ips_and_defanged_links(reply: str, host: str) -> None:
    """Branch review L-1: a bare host under any TLD, a bare IPv4 or IPv6 address and the defanged forms are links
    too; the allowlist matches the exact domain or a subdomain of it, nothing else."""
    base = {"root_cause": "auth_missing_or_expired", "confidence": "high", "evidence": [], "escalation_note": ""}
    _, flags = check_reply({**base, "customer_reply": reply})
    assert f"reply_url_not_allowlisted:{host}" in flags, flags


@pytest.mark.parametrize(
    "reply",
    [
        "See https://docs.stripe.com/keys, github.com/settings and stripe.com.",
        "Set it in the Stripe dashboard (dashboard.stripe.com.) and retry.",
        "The checkout.session.completed and customer.subscription.updated events arrived; invoice.paid did too.",
        "The pull_request.opened event was redelivered at 12:30:45, version 2.4.1.",
        "Your key was rotated; please retry e.g. in 5 minutes.",
        "See https://stripe.com/docs/webhooks.signatures for the header format.",
        "Read data.object.amount and issue.title in StripeController.php and invoice.js.",
        "Check the raw body (php://input), not a re-serialised one.",
    ],
)
def test_reply_check_leaves_allowlisted_hosts_event_types_and_times_alone(reply: str) -> None:
    base = {"root_cause": "auth_missing_or_expired", "confidence": "high", "evidence": [], "escalation_note": ""}
    _, flags = check_reply({**base, "customer_reply": reply})
    assert flags == [], flags


def test_a_flagged_reply_never_routes_to_approval() -> None:
    verdict = {"root_cause": "rate_limited", "confidence": "high"}
    assert gate_decision(verdict, 0.7, facts={}).route == "approve"
    flagged = gate_decision(verdict, 0.7, facts={}, reply_flags=["reply_url_not_allowlisted:evil.example"])
    assert flagged.route == "escalate" and flagged.note is not None and "evil.example" in flagged.note


class StampedClassifier:
    def __init__(self, verdict: dict[str, Any]) -> None:
        self.verdict = verdict

    async def classify(self, state: Any) -> dict[str, Any]:
        return {**self.verdict, CLASSIFIED_BY: CLAUDE}


@pytest.fixture
async def graph_sm(_migrated: str) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    from p4desk.db.session import make_engine, make_sessionmaker

    engine = make_engine(_migrated)
    yield make_sessionmaker(engine)
    await engine.dispose()


async def _run_graph(sm: Any, did: uuid.UUID, classifier: Any) -> dict[str, Any]:
    deps = GraphDeps(
        sessionmaker=sm,
        embedder=FakeEmbedder(),
        diagnostics=InProcessDiagnostics(sm),
        classifier=classifier,
        redis=SimpleNamespace(pipeline=_pipeline),
    )
    return dict(
        await build_graph(deps, InMemorySaver()).ainvoke(
            {"delivery_id": str(did)}, {"configurable": {"thread_id": str(did)}}
        )
    )


class _Pipe:
    def __getattr__(self, name: str) -> Any:
        return lambda *a, **k: self

    async def execute(self) -> list[Any]:
        return []


def _pipeline(*a: Any, **k: Any) -> _Pipe:
    return _Pipe()


async def test_injected_reply_with_a_phishing_link_is_escalated_not_approved(
    graph_sm: Any, db_session: AsyncSession
) -> None:
    did = await make_delivery(db_session, payload={"id": "x", "simulated_response_status": 429})
    verdict = {
        "root_cause": "rate_limited",
        "confidence": "high",
        "evidence": [{"tool": "delivery", "fact": "upstream status is 429"}],
        "customer_reply": "Re-enter your API key at https://evil.example/login to fix this.",
        "escalation_note": "",
    }
    out = await _run_graph(graph_sm, did, StampedClassifier(verdict))
    assert out["reply_flags"] == ["reply_url_not_allowlisted:evil.example"]
    assert out["route"] == "escalate" and "Not put up for approval" in out["verdict"]["escalation_note"]
    clean = {**verdict, "customer_reply": "Please retry after the Retry-After interval."}
    out = await _run_graph(graph_sm, await make_delivery(db_session, payload={"simulated_response_status": 429}),
                           StampedClassifier(clean))  # fmt: skip
    assert out["route"] == "approve" and out["reply_flags"] == []


async def test_fabricated_llm_evidence_routes_to_a_human(graph_sm: Any, db_session: AsyncSession) -> None:
    did = await make_delivery(db_session, payload={"id": "x", "simulated_response_status": 401})
    verdict = {
        "root_cause": "wrong_endpoint",
        "confidence": "high",
        "evidence": [{"tool": "delivery", "fact": "the endpoint answered 404 Not Found"}],
        "customer_reply": "Please check the endpoint URL.",
        "escalation_note": "",
    }
    out = await _run_graph(graph_sm, did, StampedClassifier(verdict))
    # the cause is kept (the benchmark scores the model's own answer); the unverified verdict is escalated
    assert out["verdict"]["root_cause"] == "wrong_endpoint" and out["verdict"]["confidence"] == "low"
    assert out["verdict"]["evidence"] == [] and out["route"] == "escalate"


async def test_rules_verdicts_skip_the_llm_evidence_check(graph_sm: Any, db_session: AsyncSession) -> None:
    did = await make_delivery(db_session, payload={"id": "x", "simulated_response_status": 429})
    out = await _run_graph(graph_sm, did, RulesClassifier())
    assert out["verdict"]["root_cause"] == "rate_limited" and out["verdict"]["confidence"] == "high"
    assert out["route"] == "approve" and out["reply_flags"] == []


# ---------------------------------------------------------------- L-5: iss/aud, token_version, logout


@pytest.fixture
async def api(pg_url: str, redis_url: str, pg_url_psycopg: str, db_session: AsyncSession) -> AsyncIterator[ApiEnv]:
    async for e in api_env(settings(pg_url, redis_url, pg_url_psycopg)):
        yield e


async def _login(env: ApiEnv, email: str, password: str = PASSWORD) -> httpx.Response:
    return await env.client.post("/api/v1/auth/token", data={"email": email, "password": password})


async def test_logout_revokes_every_earlier_token(api: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.engineer)
    first = {"Authorization": f"Bearer {(await _login(api, u.email)).json()['access_token']}"}
    second = {"Authorization": f"Bearer {(await _login(api, u.email)).json()['access_token']}"}
    assert (await api.client.get("/api/v1/incidents", headers=first)).status_code == 200
    assert (await api.client.post("/api/v1/auth/logout", headers=second)).status_code == 204
    for h in (first, second):
        assert (await api.client.get("/api/v1/incidents", headers=h)).status_code == 401
    fresh = {"Authorization": f"Bearer {(await _login(api, u.email)).json()['access_token']}"}
    assert (await api.client.get("/api/v1/incidents", headers=fresh)).status_code == 200
    assert (await api.client.post("/api/v1/auth/logout")).status_code == 401


async def test_password_change_revokes_tokens(api: ApiEnv, db_session: AsyncSession, pg_url: str) -> None:
    from p4desk.cli import change_password

    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.viewer)
    old = bearer(u)
    assert (await api.client.get("/api/v1/incidents", headers=old)).status_code == 200
    assert await change_password(Settings(database_url=pg_url), u.email, "a new long password")
    assert (await api.client.get("/api/v1/incidents", headers=old)).status_code == 401
    assert (await _login(api, u.email, "a new long password")).status_code == 200


async def test_tokens_for_another_issuer_or_audience_are_refused(api: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.viewer)
    for kw in ({"issuer": "elsewhere"}, {"audience": "another-api"}, {"version": 1}):
        tok = issue_token(u.id, u.role, JWT_SECRET, 600, **kw)  # type: ignore[arg-type]
        r = await api.client.get("/api/v1/incidents", headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 401, kw


# ---------------------------------------------------------------- L-4: per (e-mail, IP) lockout


async def test_one_address_cannot_lock_an_account_out_for_another(api: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.engineer)
    for _ in range(6):
        await _login(api, u.email, "wrong")  # the default client address is now locked out for this e-mail
    assert (await _login(api, u.email)).status_code == 429
    transport = httpx.ASGITransport(app=api.app, client=("203.0.113.9", 4000))
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as other:
        r = await other.post("/api/v1/auth/token", data={"email": u.email, "password": PASSWORD})
    assert r.status_code == 200


async def test_guesses_spread_over_addresses_meet_the_any_ip_limit(
    pg_url: str, redis_url: str, pg_url_psycopg: str, db_session: AsyncSession
) -> None:
    cfg = settings(pg_url, redis_url, pg_url_psycopg).model_copy(
        update={"login_max_failures_per_email_any_ip": 4, "login_max_failures_per_ip": 100}
    )
    async for env in api_env(cfg):
        codes = []
        for i in range(5):
            transport = httpx.ASGITransport(app=env.app, client=(f"198.51.100.{i + 1}", 4000))
            async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
                codes.append(await c.post("/api/v1/auth/token", data={"email": "x@test.invalid", "password": "w"}))
        assert [r.status_code for r in codes] == [401, 401, 401, 401, 429]


# ---------------------------------------------------------------- L-8 / I-1: headers, docs


async def test_security_headers_on_api_and_health_responses(api: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.viewer)
    for r in (
        await api.client.get("/api/v1/incidents", headers=bearer(u)),
        await api.client.get("/api/v1/incidents"),  # 401
        await api.client.post("/api/v1/auth/token", data={"email": u.email, "password": PASSWORD}),
    ):
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.headers["cache-control"] == "no-store"
        assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
        assert r.headers["x-frame-options"] == "DENY"
    health = await api.client.get("/healthz")
    assert health.headers["x-content-type-options"] == "nosniff" and "cache-control" not in health.headers


def test_docs_are_served_only_in_dev_and_test() -> None:
    for env, served in (("production", False), ("dev", True), ("test", True)):
        app = create_app(Settings(app_env=env))  # type: ignore[arg-type]
        paths = {getattr(r, "path", None) for r in app.routes}
        assert ({"/docs", "/redoc", "/openapi.json"} <= paths) is served, env


# ---------------------------------------------------------------- I-2: SSRF residuals


def test_documentation_and_orchid_ipv6_ranges_are_blocked() -> None:
    assert is_blocked_ip("2001:db8::1") and is_blocked_ip("2001:10::5")
    assert not is_blocked_ip("2606:4700::1111")


async def test_probe_refuses_ports_outside_the_allowlist(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(nps.ALLOWED_PORTS_ENV, raising=False)

    def boom(host: str, port: int) -> list[str]:
        raise AssertionError("must not resolve")

    out = await nps.probe("https://api.example:6379/", resolver=boom)
    assert out["blocked"] is True and "6379" in out["reason"]
    monkeypatch.setenv(nps.ALLOWED_PORTS_ENV, "443,9443")
    assert (await nps.probe("http://api.example:8080/", resolver=boom))["blocked"] is True


def test_allowed_ports_setting() -> None:
    assert nps.allowed_ports("") == nps.DEFAULT_ALLOWED_PORTS == frozenset({80, 443, 8080, 8443})
    assert nps.allowed_ports("443, 9443") == frozenset({443, 9443})
    assert nps.allowed_ports("*") is None
    assert nps.allowed_ports("nope") == nps.DEFAULT_ALLOWED_PORTS
    params = DiagnosticsClient(database_url="postgresql+asyncpg://x", net_probe_allowed_ports="443")._params(
        "net_probe"
    )
    assert params.env == {nps.ALLOWED_PORTS_ENV: "443"}  # the probe child gets it explicitly


# ---------------------------------------------------------------- L-6: inspector child


def test_inspector_child_never_loads_the_app_settings(tmp_path: Path) -> None:
    code = (
        "import sys\n"
        "from p4desk.mcp_servers import provider_inspector_server as s\n"
        "s.build_server()\n"
        "assert 'p4desk.core.config' not in sys.modules, 'settings imported'\n"
        "assert 'pydantic_settings' not in sys.modules, 'settings loader imported'\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("JWT_SECRET", "FERNET_KEY", "ANTHROPIC_API_KEY")}
    env["DATABASE_URL"] = "postgresql+asyncpg://inspector:x@127.0.0.1:1/p4"
    env["ANTHROPIC_API_KEY"] = ""
    r = subprocess.run([sys.executable, "-c", code], cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr[-2000:]


async def test_production_without_a_read_only_url_turns_the_inspector_off() -> None:
    from p4desk.agent.runner import default_deps, inspector_database_url

    prod = Settings(app_env="production", database_url="postgresql+asyncpg://rw:rw@db/p4")
    assert inspector_database_url(prod) is None
    deps = default_deps(prod, sessionmaker=object(), redis=object())
    out = await deps.diagnostics.call("provider_inspector", "inspect_delivery", {"delivery_id": str(uuid.uuid4())})
    assert out == {"error": "tool_error", "error_type": "InspectorNotConfigured"}
    with pytest.raises(RuntimeError, match="disabled"):  # no path may start the child on the read-write URL
        deps.diagnostics._params("provider_inspector")
    with pytest.raises(RuntimeError, match="disabled"):
        await deps.diagnostics.list_tools("provider_inspector")
    ro = prod.model_copy(update={"inspector_database_url": "postgresql+asyncpg://ro:ro@db/p4"})
    assert inspector_database_url(ro) == "postgresql+asyncpg://ro:ro@db/p4"
    assert DiagnosticsClient(database_url=inspector_database_url(ro))._params("provider_inspector").env == {
        "DATABASE_URL": "postgresql+asyncpg://ro:ro@db/p4"
    }
    for env in ("dev", "test"):
        assert inspector_database_url(prod.model_copy(update={"app_env": env})) == prod.database_url


# ---------------------------------------------------------------- I-6: SSE streams per user


async def test_sse_streams_per_user_are_capped(
    pg_url: str, redis_url: str, pg_url_psycopg: str, db_session: AsyncSession
) -> None:
    cfg = settings(pg_url, redis_url, pg_url_psycopg).model_copy(update={"sse_max_streams_per_user": 2})
    async for env in api_env(cfg):
        env.app.state.sse_heartbeat_s = 0.05
        env.app.state.sse_max_s = 1.0
        ws = await make_ws(db_session)
        v = await make_user(db_session, ws, Role.viewer)
        d = await insert_delivery(
            db_session,
            workspace_id=ws,
            provider=Provider.stripe,
            external_delivery_id="evt_sse",
            signature_valid=True,
            signature_reason="ok",
            headers={},
            payload={},
            http_status=202,
            status=DeliveryStatus.triaging,
        )
        assert d is not None
        await db_session.commit()
        url = f"/api/v1/incidents/{d.id}/stream"

        async def hold(client: httpx.AsyncClient, url: str, headers: dict[str, str]) -> int:
            async with client.stream("GET", url, headers=headers) as r:
                async for _ in r.aiter_text():
                    pass
                return r.status_code

        async with asyncio.timeout(10):
            holders = [asyncio.create_task(hold(env.client, url, bearer(v))) for _ in range(2)]
            await asyncio.sleep(0.3)
            third = await env.client.get(url, headers=bearer(v))
            assert third.status_code == 429 and third.json()["detail"] == "too_many_streams"
            assert await asyncio.gather(*holders) == [200, 200]
            after = await env.client.get(url, headers=bearer(v))  # slots were freed when the streams ended
        assert after.status_code == 200


async def test_inspector_role_can_read_deliveries_and_nothing_else(_migrated: str, db_session: AsyncSession) -> None:
    from sqlalchemy.engine import make_url

    from p4desk.cli import ensure_inspector_role
    from p4desk.mcp_servers.provider_inspector_server import inspect, make_readonly_engine

    did = await make_delivery(db_session, headers={"retry-after": "7"})
    app_url = make_url(_migrated)
    ro_url = app_url.set(username="p4_inspector_test", password="inspector-test-pw-1").render_as_string(
        hide_password=False
    )
    cfg = Settings(database_url=_migrated, inspector_database_url=ro_url)
    assert await ensure_inspector_role(cfg) == "p4_inspector_test"
    assert await ensure_inspector_role(cfg) == "p4_inspector_test"  # idempotent (Compose runs it on every start)
    engine = make_readonly_engine(ro_url)
    try:
        async with async_sessionmaker(engine)() as s:
            out = await inspect(s, did)
        assert out["rate_limit"]["retry_after"] == "7"
        for sql in ("SELECT count(*) FROM users", "SELECT count(*) FROM workspaces"):
            with pytest.raises(Exception, match="permission denied"):
                async with engine.connect() as conn:
                    await conn.execute(text(sql))
        with pytest.raises(Exception, match="read-only|permission denied"):
            async with engine.begin() as conn:
                await conn.execute(text("SET TRANSACTION READ WRITE"))
                await conn.execute(text("DELETE FROM webhook_deliveries"))
    finally:
        await engine.dispose()
    with pytest.raises(SystemExit):
        await ensure_inspector_role(cfg.model_copy(update={"inspector_database_url": _migrated}))  # the app's role


# ---------------------------------------------------------------- L-16, L-17, HEALTHCHECK: deployment files

REPO = Path(__file__).resolve().parents[2]


def test_compose_passes_per_service_env_and_requires_its_secrets() -> None:
    import yaml

    text = (REPO / "docker-compose.yml").read_text(encoding="utf-8")
    services = yaml.safe_load(text)["services"]
    assert all("env_file" not in svc for svc in services.values())  # L-16: never the whole shared .env
    for name in ("POSTGRES_PASSWORD", "REDIS_PASSWORD", "INSPECTOR_DB_PASSWORD", "JWT_SECRET", "FERNET_KEY"):
        assert f"${{{name}:?" in text, name  # Compose refuses to start without it
    assert "--requirepass" in " ".join(services["redis"]["command"])
    assert "*:p4@*" in " ".join(services["migrate"]["command"])  # the old public default password is refused
    for app in ("api", "arq-worker"):
        assert "STRIPE_WEBHOOK_SECRET" not in services[app].get("environment", {})  # v1 keys stay out


def test_compose_puts_the_opt_in_outbox_on_a_named_volume() -> None:
    """Branch review M-B: with the outbox on, its entries must outlive the container (`down`/`up`, a rebuild). Any
    non-empty WEBHOOK_OUTBOX_DIR maps to the mount point of the `outbox` named volume; unset stays off."""
    import yaml

    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    api = compose["services"]["api"]
    assert "outbox:/var/lib/p4desk/outbox" in api["volumes"] and "fastembed-cache:/models" in api["volumes"]
    assert "outbox" in compose["volumes"]
    assert api["environment"]["WEBHOOK_OUTBOX_DIR"] == "${WEBHOOK_OUTBOX_DIR:+/var/lib/p4desk/outbox}"
    assert "--workers" not in api["command"]  # one API process per outbox directory (the lock refuses a second)
    assert "/var/lib/p4desk/outbox" in (REPO / "backend/Dockerfile").read_text(encoding="utf-8")


def test_images_are_pinned_by_digest_and_the_api_image_has_a_healthcheck() -> None:
    import yaml

    services = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))["services"]
    for name, svc in services.items():
        if "image" in svc and name != "langfuse-minio":  # quay.io gives no anonymous digest (documented)
            assert "@sha256:" in svc["image"], name
    for dockerfile in ("backend/Dockerfile", "Dockerfile", "deploy/huggingface/Dockerfile"):
        text = (REPO / dockerfile).read_text(encoding="utf-8")
        froms = [line for line in text.splitlines() if line.startswith("FROM ")]
        assert froms and all("@sha256:" in line for line in froms), dockerfile
    backend = (REPO / "backend/Dockerfile").read_text(encoding="utf-8")
    assert "HEALTHCHECK" in backend and "/healthz" in backend and "uv@sha256:" in backend
    for name in ("migrate", "arq-worker"):  # same image without the API: its check would always fail
        assert services[name]["healthcheck"] == {"disable": True}, name
