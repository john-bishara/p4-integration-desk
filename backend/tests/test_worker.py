import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.worker import Worker
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.db.models import DeliveryStatus, Provider, WebhookDelivery
from p4desk.db.repositories import create_workspace, get_delivery, insert_delivery
from p4desk.db.session import make_engine, make_sessionmaker
from p4desk.worker import arq_worker
from p4desk.worker.arq_worker import reconcile_queued, triage_delivery


@pytest.fixture(autouse=True)
def _fast_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(arq_worker, "RETRY_BACKOFF_S", 0.05)


class Runner:
    def __init__(self, fail_times: int = 0, result: DeliveryStatus = DeliveryStatus.escalated) -> None:
        self.fail_times = fail_times
        self.result = result
        self.calls: list[uuid.UUID] = []

    async def __call__(self, delivery_id: uuid.UUID) -> DeliveryStatus:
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
        payload={"id": "x"},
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


from cryptography.fernet import Fernet  # noqa: E402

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


async def test_always_failing_marks_failed_after_four_tries(
    pool: ArqRedis, sm: Any, db_session: AsyncSession
) -> None:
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
    assert await pool.queued_jobs() and [j.job_id for j in await pool.queued_jobs()] == [str(old)]
    assert str(fresh) not in [j.job_id for j in await pool.queued_jobs()]
