import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from arq import Retry, create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.worker import Worker
from cryptography.fernet import Fernet
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.db.models import DeliveryStatus, Provider, WebhookDelivery
from p4desk.db.repositories import create_workspace, get_delivery, insert_delivery, set_delivery_status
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
    assert [c.coroutine for c in WorkerSettings.cron_jobs] == [reconcile_queued]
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
