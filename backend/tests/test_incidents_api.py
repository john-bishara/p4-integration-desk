"""Auth, incidents list/detail, SSE trace stream and JWT-guarded decisions."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.agent import events
from p4desk.agent.graph import GraphDeps
from p4desk.agent.mcp_client import InProcessDiagnostics
from p4desk.agent.runner import NotAwaitingApproval, TriageRunner
from p4desk.core.enums import Role
from p4desk.core.security import decode_token, hash_password, issue_token, verify_password
from p4desk.db.models import DeliveryStatus, IncidentResolution, Provider, WebhookDelivery
from p4desk.db.repositories import get_delivery, insert_delivery, set_delivery_status, upsert_resolution
from p4desk.rag.embedder import FakeEmbedder
from tests._api import JWT_SECRET, PASSWORD, ApiEnv, api_env, bearer, make_user, make_ws, settings
from tests._triage import FixedClassifier


@pytest.fixture
async def env(pg_url: str, redis_url: str, pg_url_psycopg: str, db_session: AsyncSession) -> AsyncIterator[ApiEnv]:
    async for e in api_env(settings(pg_url, redis_url, pg_url_psycopg)):
        yield e


async def _delivery(
    s: AsyncSession, ws_id: uuid.UUID, status: DeliveryStatus = DeliveryStatus.awaiting_approval
) -> uuid.UUID:
    d = await insert_delivery(
        s,
        workspace_id=ws_id,
        provider=Provider.stripe,
        external_delivery_id=f"evt_{uuid.uuid4().hex}",
        signature_valid=True,
        signature_reason="ok",
        headers={"stripe-signature": "<present>", "retry-after": "30", "user-agent": "Stripe/1.0 (+bob@example.com)"},
        payload={"id": "evt", "simulated_response_status": 429, "p4_simulated": True, "card": "4242424242424242"},
        http_status=202,
    )
    assert d is not None
    await set_delivery_status(s, d.id, status)
    await s.commit()
    return d.id


async def _status(s: AsyncSession, did: uuid.UUID) -> DeliveryStatus:
    s.expire_all()
    d = await get_delivery(s, did)
    assert d is not None
    return d.status


# ---------- password hashing + token ----------


def test_scrypt_password_hash() -> None:
    h = hash_password("pw")
    scheme, n, r, p, salt, digest = h.split("$")
    assert (scheme, n, r, p, len(bytes.fromhex(salt))) == ("scrypt", str(2**14), "8", "1", 16)
    assert verify_password("pw", h) and not verify_password("pw2", h)
    assert hash_password("pw") != h  # fresh salt
    assert not verify_password("pw", "garbage") and not verify_password("pw", "scrypt$x$y$z$00$00")


async def test_token_flow(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    u = await make_user(db_session, ws, Role.engineer)
    r = await env.client.post("/api/v1/auth/token", data={"email": u.email, "password": PASSWORD})
    assert r.status_code == 200
    body = r.json()
    assert body["token_type"] == "bearer" and body["role"] == "engineer"
    claims = decode_token(body["access_token"], JWT_SECRET)
    assert claims.user_id == u.id and claims.role is Role.engineer

    bad = await env.client.post("/api/v1/auth/token", data={"email": u.email, "password": "nope"})
    unknown = await env.client.post("/api/v1/auth/token", data={"email": "who@test.invalid", "password": PASSWORD})
    assert bad.status_code == unknown.status_code == 401
    assert bad.json() == unknown.json()  # no user enumeration


# ---------- list + detail ----------


async def test_list_and_detail_are_workspace_scoped(env: ApiEnv, db_session: AsyncSession) -> None:
    ws_a, ws_b = await make_ws(db_session), await make_ws(db_session)
    viewer = await make_user(db_session, ws_a, Role.viewer)
    mine = await _delivery(db_session, ws_a)
    theirs = await _delivery(db_session, ws_b)
    await upsert_resolution(
        db_session,
        mine,
        root_cause_code="rate_limited",
        confidence=0.9,
        evidence_citations=[
            {"chunk_id": 7, "doc_title": "Rate limits", "cause": "rate_limited", "score": 0.5},
            {"tool": "delivery", "fact": "upstream status is 429"},
        ],
        drafted_reply="Slow down.",
    )
    await db_session.commit()
    await events.publish(env.app.state.redis, str(mine), {"node": "extract", "ts": "t", "summary": "s"})

    assert (await env.client.get("/api/v1/incidents")).status_code == 401
    r = await env.client.get("/api/v1/incidents", headers=bearer(viewer))
    assert r.status_code == 200
    items = r.json()["items"]
    assert [i["id"] for i in items] == [str(mine)]
    assert items[0]["status"] == "awaiting_approval"
    assert (items[0]["provider"], items[0]["root_cause"], items[0]["confidence"]) == ("stripe", "rate_limited", 0.9)

    d = await env.client.get(f"/api/v1/incidents/{mine}", headers=bearer(viewer))
    assert d.status_code == 200
    body = d.json()
    assert body["delivery"]["headers"]["stripe-signature"] == "<present>"
    assert "bob@example.com" not in json.dumps(body)  # header values are masked
    assert "4242424242424242" not in json.dumps(body)  # payload text is never returned
    assert body["delivery"]["simulated"] is True
    assert body["resolution"]["citations"] == [
        {"chunk_id": 7, "doc_title": "Rate limits", "cause": "rate_limited", "score": 0.5}
    ]
    assert body["resolution"]["evidence"] == [{"tool": "delivery", "fact": "upstream status is 429"}]
    assert [e["node"] for e in body["events"]] == ["extract"]

    assert (await env.client.get(f"/api/v1/incidents/{theirs}", headers=bearer(viewer))).status_code == 404
    assert (await env.client.get(f"/api/v1/incidents/{uuid.uuid4()}", headers=bearer(viewer))).status_code == 404
    assert (await env.client.get("/api/v1/incidents/not-a-uuid", headers=bearer(viewer))).status_code == 404


# ---------- decision ----------


class SpyRunner:
    """Stands in for TriageRunner: counts resume calls and writes the final status like finalize would."""

    def __init__(
        self,
        sm: Any,
        delay: float = 0.2,
        fail: Exception | None = None,
        pending: bool = True,
        converge: DeliveryStatus | Exception = DeliveryStatus.escalated,
    ) -> None:
        self.sm = sm
        self.delay = delay
        self.fail = fail
        self.pending = pending
        self.converge = converge
        self.calls: list[tuple[uuid.UUID, dict[str, Any]]] = []
        self.run_calls = 0

    async def _set(self, delivery_id: uuid.UUID, status: DeliveryStatus) -> None:
        async with self.sm() as s:
            await set_delivery_status(s, delivery_id, status)
            await s.commit()

    async def resume(self, delivery_id: uuid.UUID, decision: dict[str, Any]) -> DeliveryStatus:
        self.calls.append((delivery_id, decision))
        await asyncio.sleep(self.delay)
        if self.fail is not None:
            raise self.fail
        status = DeliveryStatus.resolved if decision["action"] == "approve" else DeliveryStatus.escalated
        await self._set(delivery_id, status)
        return status

    async def pending_approval(self, delivery_id: uuid.UUID) -> bool:
        return self.pending

    async def run_triage(self, delivery_id: uuid.UUID) -> DeliveryStatus:
        self.run_calls += 1
        if isinstance(self.converge, Exception):
            raise self.converge
        await self._set(delivery_id, self.converge)
        return self.converge


async def test_decision_auth_and_status_rules(env: ApiEnv, db_session: AsyncSession) -> None:
    spy = SpyRunner(env.app.state.sessionmaker, delay=0)
    env.app.state.runner = spy
    ws, other_ws = await make_ws(db_session), await make_ws(db_session)
    viewer = await make_user(db_session, ws, Role.viewer)
    engineer = await make_user(db_session, ws, Role.engineer)
    outsider = await make_user(db_session, other_ws, Role.admin)
    did = await _delivery(db_session, ws)
    url = f"/api/v1/incidents/{did}/decision"
    body = {"action": "approve", "edited_reply": None}

    assert (await env.client.post(url, json=body)).status_code == 401
    assert (await env.client.post(url, json=body, headers={"Authorization": "Bearer junk"})).status_code == 401
    expired = issue_token(engineer.id, Role.engineer, JWT_SECRET, 1, now=1_000)
    assert (await env.client.post(url, json=body, headers={"Authorization": f"Bearer {expired}"})).status_code == 401
    ghost = {"Authorization": f"Bearer {issue_token(uuid.uuid4(), Role.admin, JWT_SECRET, 600)}"}
    assert (await env.client.post(url, json=body, headers=ghost)).status_code == 401  # sub is not a user
    assert (await env.client.post(url, json=body, headers=bearer(viewer))).status_code == 403
    assert (await env.client.post(url, json=body, headers=bearer(outsider))).status_code == 404  # other workspace
    assert (await env.client.post(url, json={"action": "ship-it"}, headers=bearer(engineer))).status_code == 422

    escalated = await _delivery(db_session, ws, DeliveryStatus.escalated)
    r = await env.client.post(f"/api/v1/incidents/{escalated}/decision", json=body, headers=bearer(engineer))
    assert r.status_code == 409
    assert spy.calls == []  # nothing above resumed the graph
    assert await _status(db_session, did) is DeliveryStatus.awaiting_approval


async def test_viewer_token_claiming_admin_is_still_a_viewer(env: ApiEnv, db_session: AsyncSession) -> None:
    """Role comes from the users row, not the token, so a demoted user's old token loses its rights."""
    env.app.state.runner = SpyRunner(env.app.state.sessionmaker, delay=0)
    ws = await make_ws(db_session)
    viewer = await make_user(db_session, ws, Role.viewer)
    did = await _delivery(db_session, ws)
    forged_role = {"Authorization": f"Bearer {issue_token(viewer.id, Role.admin, JWT_SECRET, 600)}"}
    r = await env.client.post(f"/api/v1/incidents/{did}/decision", json={"action": "approve"}, headers=forged_role)
    assert r.status_code == 403


async def test_double_decision_resumes_once(env: ApiEnv, db_session: AsyncSession) -> None:
    spy = SpyRunner(env.app.state.sessionmaker, delay=0.3)
    env.app.state.runner = spy
    ws = await make_ws(db_session)
    a, b = await make_user(db_session, ws, Role.engineer), await make_user(db_session, ws, Role.admin)
    did = await _delivery(db_session, ws)
    url = f"/api/v1/incidents/{did}/decision"

    r1, r2 = await asyncio.gather(
        env.client.post(url, json={"action": "approve", "edited_reply": "ok"}, headers=bearer(a)),
        env.client.post(url, json={"action": "reject"}, headers=bearer(b)),
    )
    assert sorted([r1.status_code, r2.status_code]) == [200, 409]
    assert len(spy.calls) == 1
    winner = r1 if r1.status_code == 200 else r2
    assert winner.json()["status"] in ("resolved", "escalated")

    late = await env.client.post(url, json={"action": "approve"}, headers=bearer(a))  # lock released, row moved on
    assert late.status_code == 409 and len(spy.calls) == 1


async def test_db_guard_blocks_second_decision_even_without_redis_lock(env: ApiEnv, db_session: AsyncSession) -> None:
    spy = SpyRunner(env.app.state.sessionmaker, delay=0.3)
    env.app.state.runner = spy
    ws = await make_ws(db_session)
    a = await make_user(db_session, ws, Role.engineer)
    did = await _delivery(db_session, ws)
    url = f"/api/v1/incidents/{did}/decision"

    first = asyncio.create_task(env.client.post(url, json={"action": "approve"}, headers=bearer(a)))
    await asyncio.sleep(0.1)
    await env.app.state.redis.delete(f"decision:{did}")  # e.g. the lock expired or Redis was flushed
    second = await env.client.post(url, json={"action": "approve"}, headers=bearer(a))
    assert second.status_code == 409
    assert (await first).status_code == 200
    assert len(spy.calls) == 1


@pytest.mark.parametrize(
    ("exc", "pending", "converge", "code", "final", "runs"),
    [
        # interrupt still pending: nothing consumed -> restore awaiting_approval, never converge
        (RuntimeError("boom"), True, DeliveryStatus.escalated, 500, DeliveryStatus.awaiting_approval, 0),
        (NotAwaitingApproval("x"), True, DeliveryStatus.escalated, 409, DeliveryStatus.awaiting_approval, 0),
        # interrupt consumed: never restore (that would 409 forever); run the thread once to converge
        (RuntimeError("boom"), False, DeliveryStatus.resolved, 200, DeliveryStatus.resolved, 1),
        (NotAwaitingApproval("x"), False, DeliveryStatus.escalated, 409, DeliveryStatus.escalated, 1),
        (RuntimeError("boom"), False, RuntimeError("again"), 500, DeliveryStatus.failed, 1),
    ],
)
async def test_failed_resume_follows_r17(
    env: ApiEnv,
    db_session: AsyncSession,
    exc: Exception,
    pending: bool,
    converge: DeliveryStatus | Exception,
    code: int,
    final: DeliveryStatus,
    runs: int,
) -> None:
    spy = SpyRunner(env.app.state.sessionmaker, delay=0, fail=exc, pending=pending, converge=converge)
    env.app.state.runner = spy
    ws = await make_ws(db_session)
    a = await make_user(db_session, ws, Role.engineer)
    did = await _delivery(db_session, ws)
    r = await env.client.post(f"/api/v1/incidents/{did}/decision", json={"action": "approve"}, headers=bearer(a))
    assert r.status_code == code
    assert await _status(db_session, did) is final
    assert spy.run_calls == runs
    assert await env.app.state.redis.exists(f"decision:{did}") == 0


async def test_finalize_failure_after_consumed_interrupt_converges(
    env: ApiEnv, db_session: AsyncSession, pg_url_psycopg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """R17 regression with the real runner: finalize fails once during resume; the row must end resolved with
    decided_by set, never stuck in awaiting_approval."""
    from p4desk.agent import nodes

    real_finalize = nodes.finalize
    failures = {"left": 1}

    async def flaky_finalize(state: Any, *, session: AsyncSession) -> dict[str, Any]:
        if failures["left"]:
            failures["left"] -= 1
            raise RuntimeError("db hiccup in finalize")
        return await real_finalize(state, session=session)

    monkeypatch.setattr(nodes, "finalize", flaky_finalize)
    sm = env.app.state.sessionmaker
    deps = GraphDeps(
        sessionmaker=sm,
        embedder=FakeEmbedder(),
        diagnostics=InProcessDiagnostics(sm),
        classifier=FixedClassifier("rate_limited", "high"),
        redis=env.app.state.redis,
    )
    runner = TriageRunner(deps, pg_url_psycopg)
    env.app.state.runner = runner
    ws = await make_ws(db_session)
    eng = await make_user(db_session, ws, Role.engineer)
    auth, eng_id = bearer(eng), eng.id
    did = await _delivery(db_session, ws, DeliveryStatus.queued)
    assert await runner.run_triage(did) is DeliveryStatus.awaiting_approval

    r = await env.client.post(f"/api/v1/incidents/{did}/decision", json={"action": "approve"}, headers=auth)
    assert r.status_code == 200 and r.json()["status"] == "resolved"
    assert failures["left"] == 0
    assert await _status(db_session, did) is DeliveryStatus.resolved
    res = (
        await db_session.execute(select(IncidentResolution).where(IncidentResolution.delivery_id == did))
    ).scalar_one()
    assert res.decision == "approve" and res.decided_by == eng_id and res.approved_by == eng_id

    # a finished thread re-run while its row says triaging writes the thread's final status back
    async with sm() as s:
        await set_delivery_status(s, did, DeliveryStatus.triaging)
        await s.commit()
    assert await runner.run_triage(did) is DeliveryStatus.resolved
    assert await _status(db_session, did) is DeliveryStatus.resolved
    assert await runner.pending_approval(did) is False


async def test_real_runner_reject_records_who_decided(
    env: ApiEnv, db_session: AsyncSession, pg_url_psycopg: str
) -> None:
    sm = env.app.state.sessionmaker
    deps = GraphDeps(
        sessionmaker=sm,
        embedder=FakeEmbedder(),
        diagnostics=InProcessDiagnostics(sm),
        classifier=FixedClassifier("rate_limited", "high"),
        redis=env.app.state.redis,
    )
    runner = TriageRunner(deps, pg_url_psycopg)
    env.app.state.runner = runner
    ws = await make_ws(db_session)
    eng = await make_user(db_session, ws, Role.engineer)
    did = await _delivery(db_session, ws, DeliveryStatus.queued)
    assert await runner.run_triage(did) is DeliveryStatus.awaiting_approval

    auth = bearer(eng)
    eng_id = eng.id
    r = await env.client.post(f"/api/v1/incidents/{did}/decision", json={"action": "reject"}, headers=auth)
    assert r.status_code == 200 and r.json()["status"] == "escalated"
    db_session.expire_all()
    res = (
        await db_session.execute(select(IncidentResolution).where(IncidentResolution.delivery_id == did))
    ).scalar_one()
    assert res.decision == "reject" and res.decided_by == eng_id and res.decided_at is not None
    assert res.approved_by is None
    detail = (await env.client.get(f"/api/v1/incidents/{did}", headers=auth)).json()
    assert detail["resolution"]["decided_by"] == str(eng_id)


# ---------- SSE ----------


def _sse_events(text: str) -> list[dict[str, Any]]:
    out = []
    for block in text.split("\n\n"):
        lines = block.split("\n")
        if "event: node" in lines:
            data = "\n".join(line[6:] for line in lines if line.startswith("data: "))
            out.append(json.loads(data))
    return out


NODES = ["extract", "retrieve", "diagnose_tools", "classify", "gate_node", "escalate", "finalize"]


async def test_sse_replays_history_until_finalize(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    v = await make_user(db_session, ws, Role.viewer)
    did = await _delivery(db_session, ws, DeliveryStatus.escalated)
    for n in NODES:
        await events.publish(env.app.state.redis, str(did), {"node": n, "ts": "t", "summary": n})

    assert (await env.client.get(f"/api/v1/incidents/{did}/stream")).status_code == 401
    async with asyncio.timeout(5):
        async with env.client.stream("GET", f"/api/v1/incidents/{did}/stream", headers=bearer(v)) as r:
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/event-stream")
            text = "".join([chunk async for chunk in r.aiter_text()])
    assert "retry: 3000" in text
    assert [e["node"] for e in _sse_events(text)] == NODES


async def test_sse_follows_live_events_with_heartbeat(env: ApiEnv, db_session: AsyncSession) -> None:
    env.app.state.sse_heartbeat_s = 0.1
    ws = await make_ws(db_session)
    v = await make_user(db_session, ws, Role.viewer)
    did = await _delivery(db_session, ws, DeliveryStatus.triaging)
    redis = env.app.state.redis
    await events.publish(redis, str(did), {"node": "extract", "ts": "t", "summary": "x"})

    async def live() -> None:
        await asyncio.sleep(0.5)
        for n in NODES[1:]:
            await events.publish(redis, str(did), {"node": n, "ts": "t", "summary": n})

    task = asyncio.create_task(live())
    async with asyncio.timeout(5):
        r = await env.client.get(f"/api/v1/incidents/{did}/stream", headers=bearer(v))
    await task
    assert [e["node"] for e in _sse_events(r.text)] == NODES  # history + live, no duplicates
    assert ": heartbeat" in r.text


async def test_sse_ends_at_max_duration(env: ApiEnv, db_session: AsyncSession) -> None:
    env.app.state.sse_heartbeat_s = 0.1
    env.app.state.sse_max_s = 0.4
    ws, other = await make_ws(db_session), await make_ws(db_session)
    v = await make_user(db_session, ws, Role.viewer)
    did = await _delivery(db_session, ws, DeliveryStatus.triaging)
    async with asyncio.timeout(5):
        r = await env.client.get(f"/api/v1/incidents/{did}/stream", headers=bearer(v))
    assert r.status_code == 200 and _sse_events(r.text) == []
    foreign = await _delivery(db_session, other, DeliveryStatus.triaging)
    assert (await env.client.get(f"/api/v1/incidents/{foreign}/stream", headers=bearer(v))).status_code == 404


async def test_list_includes_only_own_workspace_rows(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    admin = await make_user(db_session, ws, Role.admin)
    for _ in range(3):
        await _delivery(db_session, ws, DeliveryStatus.queued)
    r = await env.client.get("/api/v1/incidents", headers=bearer(admin))
    items = r.json()["items"]
    assert len(items) == 3 and all(i["root_cause"] is None and i["confidence"] is None for i in items)
    total = len((await db_session.execute(select(WebhookDelivery.id))).all())
    assert total == 3


async def test_db_guard_rejects_when_row_moved_after_lock(
    env: ApiEnv, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row leaves awaiting_approval between the status read and the CAS: the conditional UPDATE says 409."""
    spy = SpyRunner(env.app.state.sessionmaker, delay=0)
    env.app.state.runner = spy
    ws = await make_ws(db_session)
    a = await make_user(db_session, ws, Role.engineer)
    did = await _delivery(db_session, ws)
    redis = env.app.state.redis
    real_set = redis.set

    async def set_then_race(name: Any, *args: Any, **kwargs: Any) -> Any:
        out = await real_set(name, *args, **kwargs)
        if str(name).startswith("decision:"):
            async with env.app.state.sessionmaker() as s:  # e.g. a worker or another node moved it
                await set_delivery_status(s, did, DeliveryStatus.triaging)
                await s.commit()
        return out

    monkeypatch.setattr(redis, "set", set_then_race)
    r = await env.client.post(f"/api/v1/incidents/{did}/decision", json={"action": "approve"}, headers=bearer(a))
    assert r.status_code == 409
    assert spy.calls == []
    assert await _status(db_session, did) is DeliveryStatus.triaging  # a lost CAS never "restores"


async def test_sse_client_disconnect_releases_pubsub_connection(env: ApiEnv, db_session: AsyncSession) -> None:
    """Drive the ASGI app directly (httpx's ASGITransport buffers): read one frame, disconnect, check the pool."""
    env.app.state.sse_heartbeat_s = 0.1
    ws = await make_ws(db_session)
    v = await make_user(db_session, ws, Role.viewer)
    did = await _delivery(db_session, ws, DeliveryStatus.triaging)
    pool = env.app.state.redis.connection_pool
    await env.app.state.redis.ping()
    baseline = len(pool._in_use_connections)

    first_body = asyncio.Event()
    disconnect = asyncio.Event()
    request_sent = False

    async def receive() -> dict[str, Any]:
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        if message["type"] == "http.response.body" and message.get("body"):
            first_body.set()

    auth = bearer(v)["Authorization"].encode()
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "GET", "scheme": "http",
        "path": f"/api/v1/incidents/{did}/stream", "raw_path": f"/api/v1/incidents/{did}/stream".encode(),
        "query_string": b"", "root_path": "", "headers": [(b"host", b"t"), (b"authorization", auth)],
        "client": ("127.0.0.1", 1), "server": ("t", 80),
    }  # fmt: skip
    task = asyncio.create_task(env.app(scope, receive, send))
    async with asyncio.timeout(5):
        await first_body.wait()
        assert len(pool._in_use_connections) > baseline  # the pubsub holds one
        disconnect.set()
        await task
        while len(pool._in_use_connections) > baseline:
            await asyncio.sleep(0.05)
    assert len(pool._in_use_connections) == baseline


async def test_sse_terminal_incident_without_history_ends_at_once(env: ApiEnv, db_session: AsyncSession) -> None:
    ws = await make_ws(db_session)
    v = await make_user(db_session, ws, Role.viewer)
    did = await _delivery(db_session, ws, DeliveryStatus.escalated)  # default 300 s max, 15 s heartbeat
    async with asyncio.timeout(3):
        r = await env.client.get(f"/api/v1/incidents/{did}/stream", headers=bearer(v))
    assert r.status_code == 200 and "retry: 3000" in r.text and _sse_events(r.text) == []
