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

from p4desk.agent import events
from p4desk.core import ops_settings
from p4desk.core.config import enforce_config, get_settings
from p4desk.core.logging import bind_correlation_id, configure_logging
from p4desk.db.models import DeliveryStatus, WebhookDelivery
from p4desk.db.repositories import get_delivery, set_delivery_status_if
from p4desk.db.session import make_engine, make_sessionmaker
from p4desk.worker.healthy import delivery_failure_signals

log = structlog.get_logger(__name__)

MAX_TRIES = 4
RETRY_BACKOFF_S: float = 10  # defer = job_try * RETRY_BACKOFF_S
RECONCILE_AGE_S = 60
JOB_TIMEOUT_S = 300
TRIAGE_TIMEOUT_S: float = 240  # must stay below JOB_TIMEOUT_S so a hang becomes TimeoutError, not CancelledError
STUCK_TRIAGING_S = JOB_TIMEOUT_S + 60
STARTABLE = (DeliveryStatus.queued, DeliveryStatus.triaging, DeliveryStatus.failed)


async def triage_delivery(ctx: dict[str, Any], delivery_id: str, correlation_id: str | None = None) -> str:
    """`correlation_id` is the gateway's id (absent for reconciler re-enqueues and jobs queued before it existed)."""
    sm: async_sessionmaker[AsyncSession] = ctx["sessionmaker"]
    did = uuid.UUID(delivery_id)
    if correlation_id:
        bind_correlation_id(correlation_id)  # the worker's own log lines carry the gateway's id too
    async with sm() as s:
        d = await get_delivery(s, did)
        if d is None:
            log.warning("triage_delivery_missing", delivery_id=delivery_id)
            return "missing"
        if (
            d.status is DeliveryStatus.queued
            and ops_settings.healthy_short_circuit()
            and not delivery_failure_signals(d)
            and await set_delivery_status_if(s, did, DeliveryStatus.healthy, [DeliveryStatus.queued])
        ):
            await s.commit()
            await _publish_healthy(ctx, delivery_id)
            log.info("delivery_healthy", delivery_id=delivery_id)
            return DeliveryStatus.healthy.value
        if not await set_delivery_status_if(s, did, DeliveryStatus.triaging, STARTABLE):
            # awaiting_approval / escalated / resolved: someone already got further; never move it backwards
            log.info("triage_skipped", delivery_id=delivery_id, status=d.status.value)
            return d.status.value
        await s.commit()
    try:
        async with asyncio.timeout(TRIAGE_TIMEOUT_S):
            status: DeliveryStatus = await ctx["run_triage"](did, correlation_id=correlation_id)
    except Exception as exc:
        try_no: int = ctx["job_try"]
        log.error("triage_failed", delivery_id=delivery_id, job_try=try_no, error_type=type(exc).__name__)
        if try_no < MAX_TRIES:
            raise Retry(defer=try_no * RETRY_BACKOFF_S) from exc
        async with sm() as s:
            await set_delivery_status_if(s, did, DeliveryStatus.failed, [DeliveryStatus.triaging])
            await s.commit()
        raise
    async with sm() as s:
        # Only from triaging: the graph may already have written its own status, or a decision moved it on.
        await set_delivery_status_if(s, did, status, [DeliveryStatus.triaging])
        await s.commit()
    return status.value


async def _publish_healthy(ctx: dict[str, Any], delivery_id: str) -> None:
    """The incident trace of a short-circuited delivery: why it skipped triage, then the usual `finalize`
    event so an SSE viewer stops. Best effort: the status is already committed."""
    redis = ctx.get("redis")
    if redis is None:
        return
    now = datetime.now(UTC).isoformat()
    try:
        await events.publish(
            redis,
            delivery_id,
            {"node": "healthy_check", "ts": now, "summary": "signed, no failure signal: not triaged (no LLM/tools)"},
        )
        await events.publish(redis, delivery_id, {"node": "finalize", "ts": now, "summary": "status=healthy"})
    except Exception as exc:
        log.warning("healthy_event_publish_failed", delivery_id=delivery_id, error_type=type(exc).__name__)


async def reconcile_queued(ctx: dict[str, Any]) -> int:
    """Rescue stuck deliveries; returns how many jobs were enqueued.

    - `queued` for > 60 s: re-enqueue (same _job_id, so an existing job makes it a no-op).
    - `triaging` with no status change for > job_timeout + 60 s (worker killed, tries exhausted, Redis flushed):
      re-enqueue; if arq refuses because a job/result still exists under that id, mark the row `failed`
      (only if it is still `triaging`, so a concurrent status change is never overwritten).

    Note: a killed worker's leftover arq job may later re-run and overwrite `failed` with its real outcome.
    That is acceptable and self-correcting: the graph resumes from its last checkpoint for the same thread.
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
        async with sm() as s:
            changed = await set_delivery_status_if(s, uuid.UUID(did), DeliveryStatus.failed, [DeliveryStatus.triaging])
            await s.commit()
        if changed:
            log.error("stuck_triaging_marked_failed", delivery_id=did)
    if enqueued:
        log.info("reconciled", count=enqueued)
    return enqueued


async def on_startup(ctx: dict[str, Any]) -> None:
    from p4desk.agent.runner import TriageRunner, default_deps

    configure_logging()
    settings = get_settings()
    enforce_config(settings)  # same refusal as the API (M-1): one .env serves both
    engine = make_engine(settings.database_url)
    ctx["engine"] = engine
    ctx["sessionmaker"] = make_sessionmaker(engine)
    deps = default_deps(settings, sessionmaker=ctx["sessionmaker"], redis=ctx["redis"])
    ctx["run_triage"] = TriageRunner(deps, settings.checkpoint_database_url).run_triage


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
