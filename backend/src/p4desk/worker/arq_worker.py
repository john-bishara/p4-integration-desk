"""ARQ worker: triage jobs plus a reconciler that rescues deliveries stuck in `queued`."""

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
    """Re-enqueue deliveries still `queued` after 60 s. Same _job_id, so existing jobs make it a no-op."""
    sm: async_sessionmaker[AsyncSession] = ctx["sessionmaker"]
    cutoff = datetime.now(UTC) - timedelta(seconds=RECONCILE_AGE_S)
    async with sm() as s:
        q = select(WebhookDelivery.id).where(
            WebhookDelivery.status == DeliveryStatus.queued, WebhookDelivery.created_at < cutoff
        )
        ids = [str(i) for i in (await s.execute(q)).scalars()]
    enqueued = 0
    for did in ids:
        if await ctx["redis"].enqueue_job("triage_delivery", did, _job_id=did) is not None:
            enqueued += 1
    if enqueued:
        log.info("reconciled_queued", count=enqueued)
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
    job_timeout = 300
