"""Human-in-the-loop resume against the real Postgres checkpointer, across a simulated process restart."""

import uuid
from collections.abc import AsyncIterator
from typing import Any

import pytest
import structlog
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.agent import events
from p4desk.agent.graph import GraphDeps, build_graph
from p4desk.agent.mcp_client import InProcessDiagnostics
from p4desk.agent.runner import NotAwaitingApproval, TriageRunner
from p4desk.core.enums import Role
from p4desk.db.models import DeliveryStatus, IncidentResolution, User
from p4desk.db.repositories import get_delivery
from p4desk.db.session import make_engine, make_sessionmaker
from p4desk.rag.embedder import FakeEmbedder
from tests._triage import FixedClassifier, make_delivery


@pytest.fixture
async def sm(pg_url: str, db_session: AsyncSession) -> AsyncIterator[async_sessionmaker[AsyncSession]]:
    engine = make_engine(pg_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


@pytest.fixture
async def redis(redis_url: str) -> AsyncIterator[Redis]:
    r = Redis.from_url(redis_url)
    yield r
    await r.aclose()


def _deps(sm: async_sessionmaker[AsyncSession], redis: Redis, classifier: FixedClassifier) -> GraphDeps:
    return GraphDeps(
        sessionmaker=sm,
        embedder=FakeEmbedder(),
        diagnostics=InProcessDiagnostics(sm),
        classifier=classifier,
        redis=redis,
        threshold=0.8,
    )


async def _user(s: AsyncSession) -> uuid.UUID:
    from p4desk.db.models import Workspace

    ws = Workspace(name=f"w{uuid.uuid4().hex[:6]}")
    s.add(ws)
    await s.flush()
    u = User(workspace_id=ws.id, email=f"{uuid.uuid4().hex[:8]}@test.invalid", password_hash="x", role=Role.engineer)
    s.add(u)
    await s.commit()
    return u.id


async def _resolution(s: AsyncSession, did: uuid.UUID) -> IncidentResolution:
    s.expire_all()
    res = (await s.execute(select(IncidentResolution).where(IncidentResolution.delivery_id == did))).scalar_one()
    return res


async def _status(s: AsyncSession, did: uuid.UUID) -> DeliveryStatus:
    d = await get_delivery(s, did)
    assert d is not None
    return d.status


async def test_hitl_resume_after_restart(
    sm: async_sessionmaker[AsyncSession], redis: Redis, db_session: AsyncSession, pg_url_psycopg: str
) -> None:
    did = await make_delivery(db_session, headers={"retry-after": "30"}, payload={"simulated_response_status": 429})
    user_id = await _user(db_session)
    classifier = FixedClassifier("rate_limited", "high")

    first = TriageRunner(_deps(sm, redis, classifier), pg_url_psycopg)
    assert await first.run_triage(did) is DeliveryStatus.awaiting_approval
    assert await _status(db_session, did) is DeliveryStatus.awaiting_approval

    # A second run on the same thread (arq retry / leftover job) must not re-run over the pending approval.
    assert await first.run_triage(did) is DeliveryStatus.awaiting_approval
    assert classifier.calls == 1

    config = {"configurable": {"thread_id": str(did)}}
    async with AsyncPostgresSaver.from_conn_string(pg_url_psycopg) as saver:
        snap = await build_graph(_deps(sm, redis, classifier), saver).aget_state(config)
        assert snap.interrupts and snap.interrupts[0].value["delivery_id"] == str(did)
        cid = snap.values["correlation_id"]
    del first, saver, snap  # simulate the worker process dying: no graph or saver object survives
    structlog.contextvars.clear_contextvars()

    fresh = TriageRunner(_deps(sm, redis, FixedClassifier("rate_limited", "high")), pg_url_psycopg)
    with pytest.raises(ValueError):
        await fresh.resume(did, {"action": "ship-it", "user_id": str(user_id)})
    with pytest.raises(ValueError):
        await fresh.resume(did, {"action": "approve", "user_id": "not-a-uuid"})
    status = await fresh.resume(did, {"action": "approve", "edited_reply": "X", "user_id": str(user_id)})
    assert status is DeliveryStatus.resolved
    assert structlog.contextvars.get_contextvars()["correlation_id"] == cid  # the thread keeps its correlation id
    assert await _status(db_session, did) is DeliveryStatus.resolved
    res = await _resolution(db_session, did)
    assert res.drafted_reply == "X" and res.approved_by == user_id and res.approved_at is not None
    assert res.decision == "approve" and res.confidence == 0.9
    assert res.decided_by == user_id and res.decided_at is not None

    with pytest.raises(NotAwaitingApproval):  # a second decision cannot resume the graph again
        await fresh.resume(did, {"action": "reject", "user_id": str(user_id)})

    hist = [e["node"] for e in await events.history(redis, str(did))]
    assert hist == [
        "extract", "retrieve", "diagnose_tools", "classify", "gate_node", "await_approval", "finalize"
    ]  # fmt: skip


async def test_hitl_reject_escalates(
    sm: async_sessionmaker[AsyncSession], redis: Redis, db_session: AsyncSession, pg_url_psycopg: str
) -> None:
    did = await make_delivery(db_session, headers={"retry-after": "30"}, payload={"simulated_response_status": 429})
    user_id = await _user(db_session)
    runner = TriageRunner(_deps(sm, redis, FixedClassifier("rate_limited", "high")), pg_url_psycopg)
    assert await runner.run_triage(did) is DeliveryStatus.awaiting_approval
    fresh = TriageRunner(_deps(sm, redis, FixedClassifier()), pg_url_psycopg)
    assert await fresh.resume(did, {"action": "reject", "user_id": str(user_id)}) is DeliveryStatus.escalated
    assert await _status(db_session, did) is DeliveryStatus.escalated
    res = await _resolution(db_session, did)
    assert res.decision == "reject" and res.approved_by is None and res.approved_at is None
    assert res.decided_by == user_id and res.decided_at is not None  # who rejected is recorded too


class FailOnceClassifier(FixedClassifier):
    async def classify(self, state):  # type: ignore[no-untyped-def]
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("model blew up")
        return dict(self.verdict)


async def test_run_triage_continues_after_failure_and_is_idempotent_when_done(
    sm: async_sessionmaker[AsyncSession], redis: Redis, db_session: AsyncSession, pg_url_psycopg: str
) -> None:
    did = await make_delivery(db_session, payload={"simulated_response_status": 401})
    classifier = FailOnceClassifier("auth_missing_or_expired", "medium")
    runner = TriageRunner(_deps(sm, redis, classifier), pg_url_psycopg)
    with pytest.raises(RuntimeError):
        await runner.run_triage(did)  # an arq retry follows
    fresh = TriageRunner(_deps(sm, redis, classifier), pg_url_psycopg)
    assert await fresh.run_triage(did) is DeliveryStatus.escalated  # continues from the last checkpoint
    order = ["extract", "retrieve", "diagnose_tools", "classify", "gate_node", "escalate", "finalize"]
    assert [e["node"] for e in await events.history(redis, str(did))] == order
    assert await fresh.run_triage(did) is DeliveryStatus.escalated  # finished thread: nothing re-runs
    assert [e["node"] for e in await events.history(redis, str(did))] == order
    assert classifier.calls == 2
    assert (await _resolution(db_session, did)).root_cause_code == "auth_missing_or_expired"


# ---------- Langfuse trace id on the delivery row ----------


class _TraceIdLangfuse:
    """Fake Langfuse client: every observation carries the same trace id (as langfuse 5.x `obs.trace_id`)."""

    TRACE_ID = "0123456789abcdef0123456789abcdef"

    def __init__(self) -> None:
        self.names: list[str] = []

    def start_as_current_observation(self, *, name: str, as_type: str = "span", **kw: Any) -> Any:
        from contextlib import nullcontext
        from types import SimpleNamespace

        self.names.append(name)
        return nullcontext(SimpleNamespace(trace_id=self.TRACE_ID, id="span", update=lambda **k: None))

    def flush(self) -> None:
        pass


async def _trace_id(s: AsyncSession, did: uuid.UUID) -> str | None:
    s.expire_all()
    d = await get_delivery(s, did)
    assert d is not None
    return d.langfuse_trace_id


async def test_run_triage_writes_langfuse_trace_id_when_tracing_on(
    sm: async_sessionmaker[AsyncSession],
    redis: Redis,
    db_session: AsyncSession,
    pg_url_psycopg: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from p4desk.core import tracing

    fake = _TraceIdLangfuse()
    monkeypatch.setattr(tracing, "_client", fake)
    did = await make_delivery(db_session, payload={"simulated_response_status": 401})
    runner = TriageRunner(_deps(sm, redis, FixedClassifier("auth_missing_or_expired", "medium")), pg_url_psycopg)
    assert await runner.run_triage(did) is DeliveryStatus.escalated
    assert fake.names[0] == "triage"
    assert await _trace_id(db_session, did) == _TraceIdLangfuse.TRACE_ID


async def test_run_triage_writes_no_trace_id_when_tracing_off(
    sm: async_sessionmaker[AsyncSession], redis: Redis, db_session: AsyncSession, pg_url_psycopg: str
) -> None:
    did = await make_delivery(db_session, payload={"simulated_response_status": 401})
    runner = TriageRunner(_deps(sm, redis, FixedClassifier("auth_missing_or_expired", "medium")), pg_url_psycopg)
    assert await runner.run_triage(did) is DeliveryStatus.escalated
    assert await _trace_id(db_session, did) is None


async def test_trace_id_write_failure_does_not_fail_triage(
    sm: async_sessionmaker[AsyncSession],
    redis: Redis,
    db_session: AsyncSession,
    pg_url_psycopg: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from p4desk.agent import runner as runner_mod
    from p4desk.core import tracing

    async def boom(*a: Any, **k: Any) -> None:
        raise RuntimeError("db hiccup")

    monkeypatch.setattr(tracing, "_client", _TraceIdLangfuse())
    monkeypatch.setattr(runner_mod, "set_delivery_trace_id", boom)
    did = await make_delivery(db_session, payload={"simulated_response_status": 401})
    runner = TriageRunner(_deps(sm, redis, FixedClassifier("auth_missing_or_expired", "medium")), pg_url_psycopg)
    assert await runner.run_triage(did) is DeliveryStatus.escalated  # bookkeeping never fails (and retries) a triage
    assert await _trace_id(db_session, did) is None
