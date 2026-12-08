import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from arq import Retry, create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.constants import result_key_prefix
from arq.worker import Worker
from cryptography.fernet import Fernet
from sqlalchemy import update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.core.locks import decision_lock_key
from p4desk.db.models import DeliveryStatus, Provider, WebhookDelivery
from p4desk.db.repositories import (
    create_workspace,
    get_delivery,
    insert_delivery,
    set_delivery_status,
    set_delivery_status_if,
)
from p4desk.db.session import make_engine, make_sessionmaker
from p4desk.worker import arq_worker
from p4desk.worker.arq_worker import WorkerSettings, reconcile_queued, triage_delivery


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arq_worker, "RETRY_BACKOFF_S", 0.05)


class Runner:
    def __init__(self, fail_times: int = 0, result: DeliveryStatus = DeliveryStatus.escalated) -> None:
        self.fail_times = fail_times
        self.result = result
        self.calls: list[uuid.UUID] = []

    async def __call__(self, delivery_id: uuid.UUID, correlation_id: str | None = None) -> DeliveryStatus:
        self.calls.append(delivery_id)
        if len(self.calls) <= self.fail_times:
            raise RuntimeError("graph blew up")
        return self.result


@pytest.fixture
async def pool(redis_url: str) -> Any:
    p = await create_pool(RedisSettings.from_dsn(redis_url))
    await p.flushdb()
    yield p
    await p.aclose()


@pytest.fixture
async def sm(pg_url: str, db_session: AsyncSession) -> Any:
    engine = make_engine(pg_url)
    yield make_sessionmaker(engine)
    await engine.dispose()


async def _delivery(s: AsyncSession, age_s: int = 0) -> uuid.UUID:
    ws = await create_workspace(s, f"w{uuid.uuid4().hex[:6]}", {"stripe": "x"}, _KEY)
    d = await insert_delivery(
        s,
        workspace_id=ws.id,
        provider=Provider.stripe,
        external_delivery_id=f"evt_{uuid.uuid4().hex}",
        signature_valid=True,
        headers={},
        payload={"id": "x", "simulated_response_status": 500},  # a failure signal: healthy rows skip triage
    )
    assert d is not None
    if age_s:
        await s.execute(
            update(WebhookDelivery)
            .where(WebhookDelivery.id == d.id)
            .values(created_at=datetime.now(UTC) - timedelta(seconds=age_s))
        )
    await s.commit()
    return d.id


_KEY = Fernet.generate_key().decode()


def _worker(pool: ArqRedis, sm: async_sessionmaker[AsyncSession], runner: Runner) -> Worker:
    async def startup(ctx: dict[str, Any]) -> None:
        ctx["sessionmaker"] = sm
        ctx["run_triage"] = runner

    return Worker(
        functions=[triage_delivery],
        redis_pool=pool,
        burst=True,
        handle_signals=False,
        on_startup=startup,
        max_tries=4,
        poll_delay=0.05,
        health_check_interval=3600,
    )


async def _status(s: AsyncSession, did: uuid.UUID) -> DeliveryStatus:
    d = await get_delivery(s, did)
    assert d is not None
    return d.status


async def test_job_runs_triage_and_stores_status(pool: ArqRedis, sm: Any, db_session: AsyncSession) -> None:
    did = await _delivery(db_session)
    runner = Runner(result=DeliveryStatus.resolved)
    await pool.enqueue_job("triage_delivery", str(did), _job_id=str(did))
    await _worker(pool, sm, runner).main()
    assert runner.calls == [did]
    assert await _status(db_session, did) is DeliveryStatus.resolved


async def test_retry_then_success(pool: ArqRedis, sm: Any, db_session: AsyncSession) -> None:
    did = await _delivery(db_session)
    runner = Runner(fail_times=1, result=DeliveryStatus.awaiting_approval)
    await pool.enqueue_job("triage_delivery", str(did), _job_id=str(did))
    await _worker(pool, sm, runner).main()
    assert len(runner.calls) == 2
    assert await _status(db_session, did) is DeliveryStatus.awaiting_approval


async def test_always_failing_marks_failed_after_four_tries(pool: ArqRedis, sm: Any, db_session: AsyncSession) -> None:
    did = await _delivery(db_session)
    runner = Runner(fail_times=99)
    await pool.enqueue_job("triage_delivery", str(did), _job_id=str(did))
    await _worker(pool, sm, runner).main()
    assert len(runner.calls) == 4
    assert await _status(db_session, did) is DeliveryStatus.failed


async def test_same_job_id_enqueued_twice_runs_once(pool: ArqRedis, sm: Any, db_session: AsyncSession) -> None:
    did = await _delivery(db_session)
    runner = Runner()
    first = await pool.enqueue_job("triage_delivery", str(did), _job_id=str(did))
    second = await pool.enqueue_job("triage_delivery", str(did), _job_id=str(did))
    assert first is not None and second is None
    await _worker(pool, sm, runner).main()
    assert len(runner.calls) == 1


async def test_missing_delivery_returns_missing_without_raising(sm: Any, db_session: AsyncSession) -> None:
    runner = Runner()
    ctx = {"sessionmaker": sm, "run_triage": runner, "job_try": 1}
    assert await triage_delivery(ctx, str(uuid.uuid4())) == "missing"
    assert runner.calls == []


async def test_reconciler_enqueues_old_queued_once(pool: ArqRedis, sm: Any, db_session: AsyncSession) -> None:
    old = await _delivery(db_session, age_s=120)
    fresh = await _delivery(db_session, age_s=0)
    done = await _delivery(db_session, age_s=120)
    await db_session.execute(
        update(WebhookDelivery).where(WebhookDelivery.id == done).values(status=DeliveryStatus.resolved)
    )
    await db_session.commit()
    ctx = {"sessionmaker": sm, "redis": pool}
    assert await reconcile_queued(ctx) == 1
    assert await reconcile_queued(ctx) == 0  # job already exists
    assert [j.job_id for j in await pool.queued_jobs()] == [str(old)]
    assert fresh != old


async def _age(s: AsyncSession, did: uuid.UUID, status: DeliveryStatus, age_s: int) -> None:
    await s.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.id == did)
        .values(status=status, updated_at=datetime.now(UTC) - timedelta(seconds=age_s))
    )
    await s.commit()


async def test_reconciler_handles_stuck_triaging(pool: ArqRedis, sm: Any, db_session: AsyncSession) -> None:
    stale = await _delivery(db_session)
    fresh = await _delivery(db_session)
    blocked = await _delivery(db_session)
    await _age(db_session, stale, DeliveryStatus.triaging, 400)
    await _age(db_session, fresh, DeliveryStatus.triaging, 100)
    await _age(db_session, blocked, DeliveryStatus.triaging, 400)
    await pool.enqueue_job("triage_delivery", str(blocked), _job_id=str(blocked))  # job/result still exists
    ctx = {"sessionmaker": sm, "redis": pool}
    assert await reconcile_queued(ctx) == 1
    assert sorted(j.job_id for j in await pool.queued_jobs()) == sorted([str(stale), str(blocked)])
    assert await _status(db_session, blocked) is DeliveryStatus.failed
    assert await _status(db_session, stale) is DeliveryStatus.triaging
    assert await _status(db_session, fresh) is DeliveryStatus.triaging


async def test_set_delivery_status_bumps_updated_at(sm: Any, db_session: AsyncSession) -> None:
    did = await _delivery(db_session)
    await _age(db_session, did, DeliveryStatus.queued, 500)
    async with sm() as s:
        await set_delivery_status(s, did, DeliveryStatus.triaging)
        await s.commit()
    d = await get_delivery(db_session, did)
    assert d is not None and d.updated_at > datetime.now(UTC) - timedelta(seconds=30)


async def test_hanging_triage_times_out_into_retry_then_failed(
    sm: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(arq_worker, "TRIAGE_TIMEOUT_S", 0.05)

    async def hang(_: uuid.UUID, correlation_id: str | None = None) -> DeliveryStatus:
        await asyncio.sleep(30)
        return DeliveryStatus.resolved

    did = await _delivery(db_session)
    with pytest.raises(Retry):
        await triage_delivery({"sessionmaker": sm, "run_triage": hang, "job_try": 1}, str(did))
    with pytest.raises(TimeoutError):
        await triage_delivery({"sessionmaker": sm, "run_triage": hang, "job_try": 4}, str(did))
    assert await _status(db_session, did) is DeliveryStatus.failed


def test_worker_settings_smoke() -> None:
    assert WorkerSettings.max_tries == 4
    assert WorkerSettings.job_timeout == 300
    assert WorkerSettings.functions == [triage_delivery]
    assert [c.coroutine for c in WorkerSettings.cron_jobs] == [reconcile_queued, arq_worker.purge_unsigned_deliveries]
    assert arq_worker.TRIAGE_TIMEOUT_S < WorkerSettings.job_timeout


async def test_reconciler_does_not_overwrite_a_row_that_left_triaging(sm: Any, db_session: AsyncSession) -> None:
    did = await _delivery(db_session)
    await _age(db_session, did, DeliveryStatus.triaging, 400)

    class RacingRedis:
        """arq refuses the enqueue; meanwhile the leftover job finished and moved the row on."""

        async def enqueue_job(self, *args: Any, **kwargs: Any) -> None:
            async with sm() as s:
                await set_delivery_status(s, did, DeliveryStatus.resolved)
                await s.commit()
            return None

        async def exists(self, *keys: str) -> int:
            return 1  # the leftover job is still there

    assert await reconcile_queued({"sessionmaker": sm, "redis": RacingRedis()}) == 0
    assert await _status(db_session, did) is DeliveryStatus.resolved


async def test_on_startup_injects_real_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    from p4desk.agent.classifiers import RulesClassifier
    from p4desk.agent.mcp_client import DiagnosticsClient
    from p4desk.agent.runner import TriageRunner
    from p4desk.core.config import Settings

    settings = Settings(_env_file=None, llm_mode="off", anthropic_api_key=None, embedder="fake")  # type: ignore[call-arg]
    monkeypatch.setattr(arq_worker, "get_settings", lambda: settings)
    ctx: dict[str, Any] = {"redis": object()}
    await arq_worker.on_startup(ctx)
    try:
        runner = ctx["run_triage"].__self__
        assert isinstance(runner, TriageRunner)
        assert isinstance(runner.deps.classifier._inner, RulesClassifier)  # llm_mode "off" (unsigned guard wraps it)
        assert isinstance(runner.deps.diagnostics, DiagnosticsClient)  # production talks MCP over stdio
        assert runner.deps.sessionmaker is ctx["sessionmaker"] and runner.deps.redis is ctx["redis"]
    finally:
        await arq_worker.on_shutdown(ctx)


async def test_result_not_written_if_row_moved_on_meanwhile(pool: ArqRedis, sm: Any, db_session: AsyncSession) -> None:
    did = await _delivery(db_session)

    async def decided_meanwhile(delivery_id: uuid.UUID, correlation_id: str | None = None) -> DeliveryStatus:
        async with sm() as s:
            await set_delivery_status(s, delivery_id, DeliveryStatus.resolved)
            await s.commit()
        return DeliveryStatus.escalated

    assert await triage_delivery({"sessionmaker": sm, "run_triage": decided_meanwhile, "job_try": 1}, str(did))
    assert await _status(db_session, did) is DeliveryStatus.resolved


async def test_job_does_not_restart_a_row_that_got_further(sm: Any, db_session: AsyncSession) -> None:
    did = await _delivery(db_session)
    await _age(db_session, did, DeliveryStatus.awaiting_approval, 10)
    runner = Runner(result=DeliveryStatus.escalated)
    out = await triage_delivery({"sessionmaker": sm, "run_triage": runner, "job_try": 1}, str(did))
    assert out == "awaiting_approval" and runner.calls == []
    assert await _status(db_session, did) is DeliveryStatus.awaiting_approval


# ---------- formerly disclosed failure windows (DECISIONS #60) ----------


async def test_window_a_stuck_row_with_only_a_stale_arq_result_is_reenqueued_not_failed(
    pool: ArqRedis, sm: Any, db_session: AsyncSession
) -> None:
    """API died mid-decision: the row sits in `triaging`, and the original job's result (kept 3600 s) used to make
    arq refuse the re-enqueue, so the reconciler marked a decidable incident `failed`."""
    did = await _delivery(db_session)
    await pool.enqueue_job("triage_delivery", str(did), _job_id=str(did))
    await _worker(pool, sm, Runner(result=DeliveryStatus.awaiting_approval)).main()  # leaves arq:result:{did}
    assert await pool.exists(result_key_prefix + str(did))
    await _age(db_session, did, DeliveryStatus.triaging, 400)  # a decision moved it, then the API died
    ctx = {"sessionmaker": sm, "redis": pool}
    assert await reconcile_queued(ctx) == 1
    assert [j.job_id for j in await pool.queued_jobs()] == [str(did)]
    assert await _status(db_session, did) is DeliveryStatus.triaging
    runner = Runner(result=DeliveryStatus.awaiting_approval)
    await _worker(pool, sm, runner).main()
    assert runner.calls == [did] and await _status(db_session, did) is DeliveryStatus.awaiting_approval


async def test_window_b_db_error_at_job_start_is_retried(
    sm: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    did = await _delivery(db_session)
    real = arq_worker.get_delivery
    calls = {"n": 0}

    async def flaky(s: AsyncSession, delivery_id: uuid.UUID) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise OperationalError("SELECT", {}, ConnectionResetError("db restarting"))
        return await real(s, delivery_id)

    monkeypatch.setattr(arq_worker, "get_delivery", flaky)
    runner = Runner()
    ctx = {"sessionmaker": sm, "run_triage": runner, "job_try": 1}
    with pytest.raises(Retry):
        await triage_delivery(ctx, str(did))
    assert await triage_delivery({**ctx, "job_try": 2}, str(did)) == "escalated"
    assert runner.calls == [did]


async def test_window_b_queued_row_whose_job_died_at_start_is_reenqueued(
    pool: ArqRedis, sm: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every try failed before the row moved: it stays `queued` with a kept result; the reconciler must not wait
    for that result to expire (~1 h)."""
    did = await _delivery(db_session)

    async def down(s: AsyncSession, delivery_id: uuid.UUID) -> Any:
        raise OperationalError("SELECT", {}, ConnectionResetError("db down"))

    monkeypatch.setattr(arq_worker, "get_delivery", down)
    await pool.enqueue_job("triage_delivery", str(did), _job_id=str(did))
    await _worker(pool, sm, Runner()).main()
    assert await pool.exists(result_key_prefix + str(did))
    monkeypatch.undo()
    await _age_created(db_session, did, 120)
    assert await _status(db_session, did) is DeliveryStatus.queued
    assert await reconcile_queued({"sessionmaker": sm, "redis": pool}) == 1
    runner = Runner()
    await _worker(pool, sm, runner).main()
    assert runner.calls == [did] and await _status(db_session, did) is DeliveryStatus.escalated


async def test_reconciler_never_touches_a_job_that_still_exists(
    pool: ArqRedis, sm: Any, db_session: AsyncSession
) -> None:
    did = await _delivery(db_session, age_s=120)
    await pool.enqueue_job("triage_delivery", str(did), _job_id=str(did))
    assert await reconcile_queued({"sessionmaker": sm, "redis": pool}) == 0
    assert len(await pool.queued_jobs()) == 1


class MarksAwaiting:
    """Like TriageRunner.run_triage on a thread waiting at the interrupt: `_mark_awaiting` writes the status
    unconditionally. `then` runs after that write (to simulate a decision starting in between)."""

    def __init__(self, sm: Any, then: Any = None) -> None:
        self.sm, self.then, self.calls = sm, then, 0

    async def __call__(self, delivery_id: uuid.UUID, correlation_id: str | None = None) -> DeliveryStatus:
        self.calls += 1
        async with self.sm() as s:
            await set_delivery_status(s, delivery_id, DeliveryStatus.awaiting_approval)
            await s.commit()
        if self.then is not None:
            await self.then(delivery_id)
        return DeliveryStatus.awaiting_approval


async def test_window_c_job_landing_during_a_decision_leaves_the_row_alone(
    pool: ArqRedis, sm: Any, db_session: AsyncSession
) -> None:
    did = await _delivery(db_session)
    await _age(db_session, did, DeliveryStatus.triaging, 1)  # decide(): lock taken, awaiting_approval -> triaging
    await pool.set(decision_lock_key(did), "token", ex=60)
    runner = MarksAwaiting(sm)
    ctx = {"sessionmaker": sm, "run_triage": runner, "job_try": 1, "redis": pool}
    with pytest.raises(Retry):  # backs off past the lock instead of running
        await triage_delivery(ctx, str(did))
    assert runner.calls == 0
    assert await _status(db_session, did) is DeliveryStatus.triaging  # never flipped back to awaiting_approval
    assert await triage_delivery({**ctx, "job_try": arq_worker.MAX_TRIES}, str(did)) == "decision_in_progress"
    assert runner.calls == 0


async def test_window_c_trailing_write_never_regresses_a_row_a_decision_just_took(
    pool: ArqRedis, sm: Any, db_session: AsyncSession
) -> None:
    did = await _delivery(db_session)

    async def decision_starts(delivery_id: uuid.UUID) -> None:
        await pool.set(decision_lock_key(delivery_id), "token", ex=60)
        async with sm() as s:
            await set_delivery_status_if(s, delivery_id, DeliveryStatus.triaging, [DeliveryStatus.awaiting_approval])
            await s.commit()

    ctx = {"sessionmaker": sm, "run_triage": MarksAwaiting(sm, then=decision_starts), "job_try": 1, "redis": pool}
    await triage_delivery(ctx, str(did))
    assert await _status(db_session, did) is DeliveryStatus.triaging  # the decision owns it


async def test_window_c_failure_write_never_regresses_a_row_a_decision_took(
    pool: ArqRedis, sm: Any, db_session: AsyncSession
) -> None:
    did = await _delivery(db_session)

    async def decided_then_crashed(delivery_id: uuid.UUID, correlation_id: str | None = None) -> DeliveryStatus:
        async with sm() as s:
            await set_delivery_status(s, delivery_id, DeliveryStatus.awaiting_approval)
            await s.commit()
        async with sm() as s:  # a decision moves it on while this (last) try is failing
            await set_delivery_status_if(s, delivery_id, DeliveryStatus.triaging, [DeliveryStatus.awaiting_approval])
            await s.commit()
        raise RuntimeError("graph blew up")

    ctx = {"sessionmaker": sm, "run_triage": decided_then_crashed, "job_try": arq_worker.MAX_TRIES, "redis": pool}
    with pytest.raises(RuntimeError):
        await triage_delivery(ctx, str(did))
    assert await _status(db_session, did) is DeliveryStatus.triaging  # not `failed`


async def _age_created(s: AsyncSession, did: uuid.UUID, age_s: int) -> None:
    await s.execute(
        update(WebhookDelivery)
        .where(WebhookDelivery.id == did)
        .values(created_at=datetime.now(UTC) - timedelta(seconds=age_s))
    )
    await s.commit()


async def test_trace_id_write_keeps_updated_at(sm: Any, db_session: AsyncSession) -> None:
    """updated_at is the job's claim token; a Langfuse trace-id write must not void it."""
    from p4desk.db.repositories import set_delivery_trace_id

    did = await _delivery(db_session)
    await _age(db_session, did, DeliveryStatus.triaging, 30)
    before = (await get_delivery(db_session, did)).updated_at  # type: ignore[union-attr]
    async with sm() as s:
        await set_delivery_trace_id(s, did, "trace-1")
        await s.commit()
    db_session.expire_all()
    d = await get_delivery(db_session, did)
    assert d is not None and d.langfuse_trace_id == "trace-1" and d.updated_at == before


# ---------- poison deliveries never loop through the reconciler (final review finding 1) ----------


async def _kept_failure(pool: ArqRedis, did: uuid.UUID, exc: BaseException, job_try: int = 5) -> None:
    """The result arq keeps after a job's last try failed, e.g. `max 4 retries exceeded` after each try killed
    the worker process (OOM, segfault), which never reaches triage_delivery's own `failed` write."""
    from arq.jobs import serialize_result

    raw = serialize_result(
        "triage_delivery", (str(did),), {}, job_try, 0, False, exc, 0, 0, "ref", "arq:queue", str(did)
    )
    assert raw is not None
    await pool.set(result_key_prefix + str(did), raw, ex=3600)


async def test_poisoned_stuck_triaging_row_is_marked_failed_not_reenqueued(
    pool: ArqRedis, sm: Any, db_session: AsyncSession
) -> None:
    from arq.worker import JobExecutionFailed

    did = await _delivery(db_session)
    await _kept_failure(pool, did, JobExecutionFailed("max 4 retries exceeded"))
    await _age(db_session, did, DeliveryStatus.triaging, 400)
    ctx = {"sessionmaker": sm, "redis": pool}
    assert await reconcile_queued(ctx) == 0
    assert await pool.queued_jobs() == []
    assert await _status(db_session, did) is DeliveryStatus.failed


async def test_queued_row_whose_job_died_with_a_non_transient_error_is_marked_failed(
    pool: ArqRedis, sm: Any, db_session: AsyncSession
) -> None:
    did = await _delivery(db_session, age_s=120)
    await _kept_failure(pool, did, RuntimeError("crashed at start"), job_try=1)
    assert await reconcile_queued({"sessionmaker": sm, "redis": pool}) == 0
    assert await pool.queued_jobs() == []
    assert await _status(db_session, did) is DeliveryStatus.failed


async def test_reconciler_reenqueues_a_delivery_at_most_three_times_a_day(
    pool: ArqRedis, sm: Any, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A queued row whose every job dies at start (a transient error class that never clears) is re-enqueued by
    the reconciler at most RECONCILE_MAX_REENQUEUES times per 24 h, then marked `failed`."""

    async def down(s: AsyncSession, delivery_id: uuid.UUID) -> Any:
        raise OperationalError("SELECT", {}, ConnectionResetError("db down"))

    did = await _delivery(db_session, age_s=120)
    ctx = {"sessionmaker": sm, "redis": pool}
    await pool.enqueue_job("triage_delivery", str(did), _job_id=str(did))
    for cycle in range(arq_worker.RECONCILE_MAX_REENQUEUES + 1):
        monkeypatch.setattr(arq_worker, "get_delivery", down)
        await _worker(pool, sm, Runner()).main()  # every try dies at start; the row stays queued
        monkeypatch.undo()
        monkeypatch.setattr(arq_worker, "RETRY_BACKOFF_S", 0.05)
        assert await pool.exists(result_key_prefix + str(did))
        expected = 1 if cycle < arq_worker.RECONCILE_MAX_REENQUEUES else 0
        assert await reconcile_queued(ctx) == expected, cycle
    assert await pool.queued_jobs() == []
    assert await _status(db_session, did) is DeliveryStatus.failed
    assert 0 < await pool.ttl(arq_worker.reconcile_count_key(str(did))) <= 86400
