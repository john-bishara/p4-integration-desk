"""Final review fix wave: I-2 MCP wiring, I-3 proposal visible, I-4 unsigned deliveries, I-5 logging and
correlation id, M-1 config refusal, M-5 unapplied decision, M-8 embedder lock, benchmark DB guard."""

from __future__ import annotations

import sys
import threading
import time
import types
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from p4desk.agent import nodes
from p4desk.agent.classifiers import RulesClassifier
from p4desk.agent.graph import GraphDeps
from p4desk.agent.mcp_client import DiagnosticsClient, InProcessDiagnostics
from p4desk.agent.runner import TriageRunner, default_deps
from p4desk.core.config import Settings
from p4desk.core.enums import Role
from p4desk.db.models import DeliveryStatus, Provider
from p4desk.rag.embedder import FakeEmbedder
from tests._api import ApiEnv, api_env, bearer, make_user, make_ws, settings
from tests._triage import FixedClassifier, make_delivery


def _settings(**kw: Any) -> Settings:
    base: dict[str, Any] = {"_env_file": None, "embedder": "fake", "llm_mode": "off"}
    return Settings(**{**base, **kw})


@pytest.fixture
async def env(pg_url: str, redis_url: str, pg_url_psycopg: str, db_session: AsyncSession) -> AsyncIterator[ApiEnv]:
    async for e in api_env(settings(pg_url, redis_url, pg_url_psycopg)):
        yield e


# ---------- I-2: production triage talks MCP over stdio ----------


def test_default_deps_uses_stdio_mcp_client() -> None:
    s = _settings(database_url="postgresql+asyncpg://u:p@db.example:5432/prod")
    deps = default_deps(s, sessionmaker=object(), redis=object())
    assert isinstance(deps.diagnostics, DiagnosticsClient)
    assert not isinstance(deps.diagnostics, InProcessDiagnostics)
    # the child is launched with this interpreter and gets only the DB URL it needs
    assert deps.diagnostics._python == sys.executable
    params = deps.diagnostics._params("provider_inspector")
    assert params.args == ["-m", "p4desk.mcp_servers.provider_inspector_server"]
    assert params.env == {"DATABASE_URL": "postgresql+asyncpg://u:p@db.example:5432/prod"}
    # mcp's allow-listed env plus the probe's port allowlist only (I-2): no app secrets
    assert deps.diagnostics._params("net_probe").env == {"NET_PROBE_ALLOWED_PORTS": "80,443,8080,8443"}


# ---------- I-4: unsigned deliveries get no probe and no Claude call ----------


async def test_extract_drops_endpoint_url_of_unsigned_delivery(db_session: AsyncSession) -> None:
    payload = {"id": "evt", "endpoint_url": "http://attacker.example:8081/x?q"}
    bad = await make_delivery(
        db_session, provider=Provider.stripe, signature_valid=False, signature_reason="signature_mismatch",
        payload=payload, http_status=401,
    )  # fmt: skip
    good = await make_delivery(db_session, provider=Provider.stripe, payload=payload, http_status=202)
    facts_bad = (await nodes.extract({"delivery_id": str(bad)}, session=db_session))["facts"]
    facts_good = (await nodes.extract({"delivery_id": str(good)}, session=db_session))["facts"]
    assert "endpoint_url" not in facts_bad and facts_bad["endpoint_url_skipped"] == "unsigned"
    assert facts_good["endpoint_url"] == payload["endpoint_url"]

    class Spy:
        calls: list[str] = []

        async def call(self, server: str, tool: str, args: dict[str, Any]) -> dict[str, Any]:
            self.calls.append(server)
            return {"provider": "stripe"}

    spy = Spy()
    await nodes.diagnose_tools({"delivery_id": str(bad), "facts": facts_bad}, diagnostics=spy)
    assert spy.calls == ["provider_inspector"]  # no net probe of the payload-supplied URL


async def test_unsigned_delivery_never_reaches_the_llm_classifier() -> None:
    s = _settings(llm_mode="live", anthropic_api_key="test-key-not-real")
    deps = default_deps(s, sessionmaker=object(), redis=object())
    inner = FixedClassifier("rate_limited", "high")
    deps.classifier._inner = inner  # type: ignore[attr-defined]
    unsigned = {"facts": {"provider": "stripe", "signature_valid": False, "signature_reason": "signature_mismatch"}}
    v = await deps.classifier.classify(unsigned)  # type: ignore[arg-type]
    assert inner.calls == 0
    assert v["root_cause"] == "signature_mismatch"
    assert "unsigned" in v["escalation_note"].lower() and "rules" in v["escalation_note"].lower()
    signed = {"facts": {"provider": "stripe", "signature_valid": True, "signature_reason": "ok"}}
    assert (await deps.classifier.classify(signed))["root_cause"] == "rate_limited"  # type: ignore[arg-type]
    assert inner.calls == 1


async def test_rules_mode_marks_unsigned_incidents_too() -> None:
    from p4desk.agent.classifiers import UnsignedUsesRules

    deps = default_deps(_settings(), sessionmaker=object(), redis=object())
    assert isinstance(deps.classifier, UnsignedUsesRules) and isinstance(deps.classifier._inner, RulesClassifier)
    v = await deps.classifier.classify({"facts": {"signature_valid": False, "signature_reason": "timestamp_too_old"}})
    assert v["root_cause"] == "timestamp_too_old" and "no LLM call" in v["escalation_note"]


# ---------- I-3: the approver sees the proposal ----------


async def test_awaiting_incident_shows_draft_verdict_and_evidence(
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
    from tests.test_incidents_api import _delivery

    did = await _delivery(db_session, ws, DeliveryStatus.queued)
    assert await runner.run_triage(did) is DeliveryStatus.awaiting_approval
    detail = (await env.client.get(f"/api/v1/incidents/{did}", headers=bearer(eng))).json()
    assert detail["delivery"]["status"] == "awaiting_approval"
    assert detail["resolution"] is None
    p = detail["proposal"]
    assert p["root_cause"] == "rate_limited" and p["confidence"] == 0.9
    assert p["drafted_reply"] == "Please slow down and retry after the Retry-After interval."
    assert p["evidence"] == [{"tool": "provider_inspector", "fact": "upstream status 429"}]
    assert p["decision"] is None


async def test_awaiting_row_without_a_thread_has_no_proposal(env: ApiEnv, db_session: AsyncSession) -> None:
    from tests.test_incidents_api import SpyRunner, _delivery

    env.app.state.runner = SpyRunner(env.app.state.sessionmaker)  # no proposal() method: tolerated
    ws = await make_ws(db_session)
    eng = await make_user(db_session, ws, Role.engineer)
    did = await _delivery(db_session, ws)
    r = await env.client.get(f"/api/v1/incidents/{did}", headers=bearer(eng))
    assert r.status_code == 200 and r.json()["proposal"] is None


# ---------- M-5: a decision that was not applied is never a 200 ----------


async def test_pending_check_failure_then_converge_to_awaiting_is_500(env: ApiEnv, db_session: AsyncSession) -> None:
    from tests.test_incidents_api import SpyRunner, _delivery, _status

    class Flaky(SpyRunner):
        async def pending_approval(self, delivery_id: uuid.UUID) -> bool:
            raise RuntimeError("checkpoint db down")

    spy = Flaky(env.app.state.sessionmaker, delay=0, fail=RuntimeError("boom"),
                converge=DeliveryStatus.awaiting_approval)  # fmt: skip
    env.app.state.runner = spy
    ws = await make_ws(db_session)
    eng = await make_user(db_session, ws, Role.engineer)
    did = await _delivery(db_session, ws)
    r = await env.client.post(f"/api/v1/incidents/{did}/decision", json={"action": "approve"}, headers=bearer(eng))
    assert r.status_code == 500 and r.json()["detail"] == "resume_failed"
    assert await _status(db_session, did) is DeliveryStatus.awaiting_approval  # decidable again


# ---------- I-5: JSON logs and one correlation id end to end ----------


async def test_api_lifespan_configures_json_logging(
    pg_url: str, redis_url: str, pg_url_psycopg: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from p4desk.api import main

    calls: list[int] = []
    monkeypatch.setattr(main, "configure_logging", lambda: calls.append(1))
    app = main.create_app(settings(pg_url, redis_url, pg_url_psycopg))
    async with app.router.lifespan_context(app):
        assert calls == [1]


async def test_worker_startup_configures_json_logging(monkeypatch: pytest.MonkeyPatch) -> None:
    from p4desk.worker import arq_worker

    calls: list[int] = []
    monkeypatch.setattr(arq_worker, "configure_logging", lambda: calls.append(1))
    monkeypatch.setattr(arq_worker, "get_settings", lambda: _settings())
    ctx: dict[str, Any] = {"redis": object()}
    await arq_worker.on_startup(ctx)
    try:
        assert calls == [1]
    finally:
        await arq_worker.on_shutdown(ctx)


def test_configure_logging_renders_json(capsys: pytest.CaptureFixture[str]) -> None:
    import json

    import structlog

    from p4desk.core.logging import bind_correlation_id, configure_logging

    try:
        configure_logging()
        bind_correlation_id("cid123")
        structlog.get_logger("t").info("hello", delivery_id="d1")
        line = capsys.readouterr().out.strip().splitlines()[-1]
        assert json.loads(line)["correlation_id"] == "cid123"
    finally:
        structlog.reset_defaults()


async def test_gateway_passes_correlation_id_to_the_job(env: ApiEnv, db_session: AsyncSession) -> None:
    import hashlib
    import hmac
    import json

    ws = await make_ws(db_session, secrets={"github": "ghsecret"})
    body = json.dumps({"action": "opened"}).encode()
    sig = "sha256=" + hmac.new(b"ghsecret", body, hashlib.sha256).hexdigest()
    r = await env.client.post(
        f"/api/v1/webhooks/github/{ws}",
        content=body,
        headers={"X-Hub-Signature-256": sig, "X-GitHub-Delivery": uuid.uuid4().hex, "X-Correlation-Id": "abc-123",
                 "Content-Type": "application/json"},
    )  # fmt: skip
    assert r.status_code == 202 and r.headers["x-correlation-id"] == "abc-123"
    name, args, kwargs = env.arq.calls[-1]
    did = r.json()["delivery_id"]
    assert (name, args, kwargs) == ("triage_delivery", (did, "abc-123"), {"_job_id": did})


async def test_worker_hands_the_job_correlation_id_to_the_runner(pg_url: str, db_session: AsyncSession) -> None:
    from p4desk.db.session import make_engine, make_sessionmaker
    from p4desk.worker.arq_worker import triage_delivery

    failing = {"id": "x", "simulated_response_status": 500}  # a failure signal: healthy rows skip triage
    did = await make_delivery(db_session, payload=failing)
    seen: list[tuple[uuid.UUID, str | None]] = []

    async def run(delivery_id: uuid.UUID, correlation_id: str | None = None) -> DeliveryStatus:
        seen.append((delivery_id, correlation_id))
        return DeliveryStatus.escalated

    engine = make_engine(pg_url)
    try:
        ctx = {"sessionmaker": make_sessionmaker(engine), "run_triage": run, "job_try": 1}
        assert await triage_delivery(ctx, str(did), "abc-123") == "escalated"
        old_job = str(await make_delivery(db_session, payload=failing))
        assert await triage_delivery(ctx, old_job) == "escalated"  # old 1-arg job
    finally:
        await engine.dispose()
    assert seen[0] == (did, "abc-123") and seen[1][1] is None


async def test_runner_seeds_thread_with_given_correlation_id(
    db_session: AsyncSession, pg_url: str, redis_url: str, pg_url_psycopg: str
) -> None:
    from redis.asyncio import Redis

    from p4desk.db.session import make_engine, make_sessionmaker

    engine = make_engine(pg_url)
    redis = Redis.from_url(redis_url)
    try:
        sm = make_sessionmaker(engine)
        deps = GraphDeps(sessionmaker=sm, embedder=FakeEmbedder(), diagnostics=InProcessDiagnostics(sm),
                         classifier=FixedClassifier("rate_limited", "low"), redis=redis)  # fmt: skip
        runner = TriageRunner(deps, pg_url_psycopg)
        did = await make_delivery(db_session)
        await runner.run_triage(did, correlation_id="gw-cid-1")
        async with __import__("p4desk.agent.runner", fromlist=["open_saver"]).open_saver(pg_url_psycopg) as saver:
            from p4desk.agent.graph import build_graph

            snap = await build_graph(deps, saver).aget_state({"configurable": {"thread_id": str(did)}})
        assert snap.values["correlation_id"] == "gw-cid-1"
    finally:
        await redis.aclose()
        await engine.dispose()


# ---------- M-1: no public default secrets outside test settings ----------


def test_config_problems_names_default_jwt_and_missing_fernet() -> None:
    from p4desk.core.config import config_problems

    probs = config_problems(_settings())
    assert any("JWT_SECRET" in p for p in probs) and any("FERNET_KEY" in p for p in probs)
    ok = _settings(jwt_secret="y" * 40, fernet_key="k")
    assert config_problems(ok) == []
    assert any("JWT_SECRET" in p for p in config_problems(_settings(jwt_secret="short", fernet_key="k")))


async def test_api_refuses_to_start_with_public_defaults_outside_test(pg_url: str, redis_url: str) -> None:
    from p4desk.api.main import create_app

    app = create_app(_settings(app_env="production", database_url=pg_url, redis_url=redis_url))
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        async with app.router.lifespan_context(app):
            pass


async def test_worker_refuses_to_start_with_public_defaults_outside_test(monkeypatch: pytest.MonkeyPatch) -> None:
    from p4desk.worker import arq_worker

    monkeypatch.setattr(arq_worker, "get_settings", lambda: _settings(app_env="production"))
    with pytest.raises(RuntimeError, match="FERNET_KEY"):
        await arq_worker.on_startup({"redis": object()})


async def test_healthz_reports_config_problems(pg_url: str, redis_url: str) -> None:
    from p4desk.api.main import create_app

    app = create_app(_settings(database_url=pg_url, redis_url=redis_url))  # test env: starts, but reports
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
            r = await c.get("/healthz")
    assert r.status_code == 503
    assert r.json() == {"status": "degraded", "db": True, "redis": True, "config": False}


# ---------- M-8: the fastembed model loads once under concurrency ----------


def test_fastembedder_loads_model_once_across_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    from p4desk.rag.embedder import FastEmbedder

    loads: list[int] = []

    class SlowModel:
        def __init__(self, model_name: str) -> None:
            time.sleep(0.2)
            loads.append(1)

        def embed(self, texts: list[str]) -> list[list[float]]:
            return [[0.0] * 384 for _ in texts]

    monkeypatch.setitem(sys.modules, "fastembed", types.SimpleNamespace(TextEmbedding=SlowModel))
    emb = FastEmbedder()
    barrier = threading.Barrier(8)

    def work() -> None:
        barrier.wait()
        emb.embed(["x"])

    threads = [threading.Thread(target=work) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert loads == [1]


# ---------- benchmark: a fake embedder never overwrites a real DB's runbook vectors ----------


def test_fake_embedder_benchmark_needs_explicit_or_bench_db(monkeypatch: pytest.MonkeyPatch, tmp_path: Any) -> None:
    from benchmarks import run_benchmark

    out = ["--out", str(tmp_path / "x.json")]
    monkeypatch.delenv("DATABASE_URL", raising=False)
    with pytest.raises(SystemExit):
        run_benchmark.parse_args(["--embedder", "fake", *out])
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://p4:p4@h:5432/p4")
    with pytest.raises(SystemExit):
        run_benchmark.parse_args(["--embedder", "fake", *out])
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://p4:p4@h:5432/p4bench")
    run_benchmark.parse_args(["--embedder", "fake", *out])
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://p4:p4@h:5432/p4")
    run_benchmark.parse_args(["--embedder", "fake", "--database-url", "postgresql+asyncpg://p4:p4@h/p4", *out])
    run_benchmark.parse_args(["--embedder", "fastembed", *out])  # real embedder: no guard needed
