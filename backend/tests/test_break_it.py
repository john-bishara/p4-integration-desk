"""Break-it demo: each scenario goes through the real gateway and triages to the expected root cause."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.agent.classifiers import RulesClassifier
from p4desk.agent.graph import GraphDeps, build_graph
from p4desk.agent.mcp_client import InProcessDiagnostics
from p4desk.core.enums import Role
from p4desk.db.models import WebhookDelivery
from p4desk.rag.embedder import FakeEmbedder
from tests._api import ApiEnv, api_env, bearer, make_user, make_ws, settings

SECRETS = {"stripe": "whsec_demo_stripe_secret", "github": "demo_github_secret"}


class ExpiredCertConnector:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    async def __call__(
        self, ip: str, port: int, server_hostname: str, timeout: float, *, use_tls: bool, path: str
    ) -> dict[str, Any]:
        self.calls.append((ip, server_hostname))
        return {
            "tls_ok": False,
            "cert_not_after": "2015-04-12T23:59:59+00:00",
            "tls_error": "certificate has expired",
            "error": "tls_handshake_failed",
        }


@pytest.fixture
async def env(pg_url: str, redis_url: str, pg_url_psycopg: str, db_session: AsyncSession) -> AsyncIterator[ApiEnv]:
    async for e in api_env(settings(pg_url, redis_url, pg_url_psycopg)):
        yield e


async def _demo(s: AsyncSession) -> uuid.UUID:
    return await make_ws(s, "demo", SECRETS)


async def _rows(s: AsyncSession, ids: list[str]) -> list[WebhookDelivery]:
    s.expire_all()
    q = select(WebhookDelivery).where(WebhookDelivery.id.in_([uuid.UUID(i) for i in ids]))
    return list((await s.execute(q)).scalars().all())


async def _triage(env: ApiEnv, did: str, connector: ExpiredCertConnector) -> dict[str, Any]:
    sm = env.app.state.sessionmaker
    diag = InProcessDiagnostics(sm, resolver=lambda host, port: ["93.184.216.34"], connector=connector)
    deps = GraphDeps(
        sessionmaker=sm,
        embedder=FakeEmbedder(),
        diagnostics=diag,
        classifier=RulesClassifier(),
        redis=env.app.state.redis,
    )
    out: dict[str, Any] = await build_graph(deps, InMemorySaver()).ainvoke(
        {"delivery_id": did}, {"configurable": {"thread_id": did}}
    )
    return out


@pytest.mark.parametrize(
    ("scenario", "count", "root_cause"),
    [
        ("invalid_stripe_secret", 1, "signature_mismatch"),
        ("github_missing_repo_scope", 1, "insufficient_scope"),
        ("rate_limit_429_burst", 5, "rate_limited"),
        ("expired_tls_certificate", 1, "needs_human"),
    ],
)
async def test_break_it_scenario(
    env: ApiEnv, db_session: AsyncSession, scenario: str, count: int, root_cause: str
) -> None:
    ws = await _demo(db_session)
    eng = await make_user(db_session, ws, Role.engineer)
    r = await env.client.post("/api/v1/demo/break-it", json={"scenario": scenario}, headers=bearer(eng))
    assert r.status_code == 200, r.text
    ids = r.json()["delivery_ids"]
    assert len(ids) == count == len(set(ids))
    assert [c[2]["_job_id"] for c in env.arq.calls] == ids  # went through the gateway and was enqueued
    rows = await _rows(db_session, ids)
    assert len(rows) == count
    assert all(row.workspace_id == ws and row.payload.get("p4_simulated") is True for row in rows)

    connector = ExpiredCertConnector()
    for did in ids:
        out = await _triage(env, did, connector)
        assert out["verdict"]["root_cause"] == root_cause
        insp = out["diagnostics"]["provider_inspector"]
        assert "p4_simulated" not in json.dumps(insp)  # the simulation label never reaches the inspector output

    row = rows[0]
    if scenario == "invalid_stripe_secret":
        assert row.signature_valid is False and row.signature_reason == "signature_mismatch"
    elif scenario == "github_missing_repo_scope":
        assert row.headers["x-accepted-oauth-scopes"] == "repo" and row.headers["x-oauth-scopes"] == "read:org"
        assert row.payload["simulated_response_status"] == 403
    elif scenario == "rate_limit_429_burst":
        assert all(x.headers["retry-after"] == "30" and x.payload["simulated_response_status"] == 429 for x in rows)
    else:
        assert row.signature_valid is True and row.payload["endpoint_url"] == "https://expired.badssl.com/"
        assert connector.calls == [("93.184.216.34", "expired.badssl.com")]
        out = await _triage(env, ids[0], connector)
        assert out["route"] == "escalate"
        assert any("certificate expired on 2015-04-12" in e["fact"] for e in out["verdict"]["evidence"])


async def test_break_it_rbac_and_rate_limit(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await _demo(db_session)
    other = await make_ws(db_session)
    viewer = await make_user(db_session, ws, Role.viewer)
    admin = await make_user(db_session, ws, Role.admin)
    outsider = await make_user(db_session, other, Role.admin)
    url = "/api/v1/demo/break-it"
    body = {"scenario": "invalid_stripe_secret"}

    assert (await env.client.post(url, json=body)).status_code == 401
    assert (await env.client.post(url, json=body, headers=bearer(viewer))).status_code == 403
    assert (await env.client.post(url, json=body, headers=bearer(outsider))).status_code == 403  # not the demo ws
    assert (await env.client.post(url, json={"scenario": "drop_tables"}, headers=bearer(admin))).status_code == 422
    assert env.arq.calls == []

    assert (await env.client.post(url, json=body, headers=bearer(admin))).status_code == 200
    again = await env.client.post(url, json=body, headers=bearer(admin))
    assert again.status_code == 429  # one break-it per user per 5 s
    assert len(env.arq.calls) == 1


async def test_break_it_without_demo_workspace_is_404(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session, "not-demo")
    admin = await make_user(db_session, ws, Role.admin)
    r = await env.client.post(
        "/api/v1/demo/break-it", json={"scenario": "invalid_stripe_secret"}, headers=bearer(admin)
    )
    assert r.status_code == 404
