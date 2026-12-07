"""ARQ worker: triage jobs plus a reconciler that rescues deliveries stuck in `queued`."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from arq import Retry, cron
from arq.connections import RedisSettings
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.core.config import get_settings
from p4desk.db.models import DeliveryStatus, WebhookDelivery
from p4desk.db.repositories import get_delivery, set_delivery_status
from p4desk.db.session import make_engine, make_sessionmaker

log = structlog.get_logger(__name__)

MAX_TRIES = 4
RETRY_BACKOFF_S: float = 10  # defer = job_try * RETRY_BACKOFF_S
RECONCILE_AGE_S = 60
JOB_TIMEOUT_S = 300
TRIAGE_TIMEOUT_S: float = 240  # must stay below JOB_TIMEOUT_S so a hang becomes TimeoutError, not CancelledError
STUCK_TRIAGING_S = JOB_TIMEOUT_S + 60


async def _stub_run_triage(delivery_id: uuid.UUID) -> DeliveryStatus:
    """Placeholder until Task 9 supplies p4desk.agent.runner.run_triage."""
    return DeliveryStatus.escalated


async def triage_delivery(ctx: dict[str, Any], delivery_id: str) -> str:
    sm: async_sessionmaker[AsyncSession] = ctx["sessionmaker"]
    did = uuid.UUID(delivery_id)
    async with sm() as s:
        if await get_delivery(s, did) is None:
            log.warning("triage_delivery_missing", delivery_id=delivery_id)
            return "missing"
        await set_delivery_status(s, did, DeliveryStatus.triaging)
        await s.commit()
    try:
        async with asyncio.timeout(TRIAGE_TIMEOUT_S):
            status: DeliveryStatus = await ctx["run_triage"](did)
    except Exception as exc:
        try_no: int = ctx["job_try"]
        log.error("triage_failed", delivery_id=delivery_id, job_try=try_no, error_type=type(exc).__name__)
        if try_no < MAX_TRIES:
            raise Retry(defer=try_no * RETRY_BACKOFF_S) from exc
        async with sm() as s:
            await set_delivery_status(s, did, DeliveryStatus.failed)
            await s.commit()
        raise
    async with sm() as s:
        await set_delivery_status(s, did, status)
        await s.commit()
    return status.value


async def reconcile_queued(ctx: dict[str, Any]) -> int:
    """Rescue stuck deliveries; returns how many jobs were enqueued.

    - `queued` for > 60 s: re-enqueue (same _job_id, so an existing job makes it a no-op).
    - `triaging` with no status change for > job_timeout + 60 s (worker killed, tries exhausted, Redis flushed):
      re-enqueue; if arq refuses because a job/result still exists under that id, mark the row `failed`.
    """
    sm: async_sessionmaker[AsyncSession] = ctx["sessionmaker"]
    now = datetime.now(UTC)
    async with sm() as s:
        queued = select(WebhookDelivery.id).where(
            WebhookDelivery.status == DeliveryStatus.queued,
            WebhookDelivery.created_at < now - timedelta(seconds=RECONCILE_AGE_S),
        )
        stuck = select(WebhookDelivery.id).where(
            WebhookDelivery.status == DeliveryStatus.triaging,
            WebhookDelivery.updated_at < now - timedelta(seconds=STUCK_TRIAGING_S),
        )
        queued_ids = [str(i) for i in (await s.execute(queued)).scalars()]
        stuck_ids = [str(i) for i in (await s.execute(stuck)).scalars()]
    enqueued = 0
    for did in queued_ids:
        if await ctx["redis"].enqueue_job("triage_delivery", did, _job_id=did) is not None:
            enqueued += 1
    for did in stuck_ids:
        if await ctx["redis"].enqueue_job("triage_delivery", did, _job_id=did) is not None:
            enqueued += 1
            continue
        log.error("stuck_triaging_marked_failed", delivery_id=did)
        async with sm() as s:
            await set_delivery_status(s, uuid.UUID(did), DeliveryStatus.failed)
            await s.commit()
    if enqueued:
        log.info("reconciled", count=enqueued)
    return enqueued


async def on_startup(ctx: dict[str, Any]) -> None:
    engine = make_engine(get_settings().database_url)
    ctx["engine"] = engine
    ctx["sessionmaker"] = make_sessionmaker(engine)
    ctx["run_triage"] = _stub_run_triage  # Task 9 swaps in p4desk.agent.runner.run_triage


async def on_shutdown(ctx: dict[str, Any]) -> None:
    await ctx["engine"].dispose()


class WorkerSettings:
    functions: list[Any] = [triage_delivery]
    cron_jobs: list[Any] = [cron(reconcile_queued, second=0, run_at_startup=False)]
    on_startup = on_startup
    on_shutdown = on_shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_tries = MAX_TRIES
    job_timeout = JOB_TIMEOUT_S
