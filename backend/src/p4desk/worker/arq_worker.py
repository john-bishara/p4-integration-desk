"""ARQ worker: triage jobs plus a reconciler that rescues deliveries stuck in `queued` or `triaging`.

Row ownership (DECISIONS #60):
- A job claims the row with a compare-and-set to `triaging` that returns the new `updated_at` (the claim token).
  Its closing write (result or `failed`) only lands if the row is still `triaging` with that same `updated_at`,
  so any write since the claim (the graph's own status, a decision moving it) wins.
- The claim checks the `decision:{id}` lock before it commits. `decide()` takes the lock before it moves the row,
  so a job that would claim a row being decided sees the lock and rolls back (row untouched), then retries later.
- A database or Redis error while starting a job is an arq retry, not a dead job.
- The reconciler clears a finished job's kept arq result (never a live job's) so it can re-enqueue, but only a
  result that records a success or a transient start error, and at most RECONCILE_MAX_REENQUEUES times per
  delivery per 24 h. A failed result (e.g. arq's `max N retries exceeded` after each try killed the worker) marks
  the row `failed` instead, so a poison delivery cannot loop (DECISIONS #64).
"""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from arq import Retry, cron
from arq.connections import RedisSettings
from arq.constants import in_progress_key_prefix, job_key_prefix, result_key_prefix
from arq.jobs import Job
from redis.exceptions import RedisError
from sqlalchemy import func, select, update
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.agent import events
from p4desk.core import ops_settings
from p4desk.core.config import enforce_config, get_settings
from p4desk.core.locks import DECISION_LOCK_TTL_S, decision_lock_key
from p4desk.core.logging import bind_correlation_id, configure_logging
from p4desk.db.models import DeliveryStatus, WebhookDelivery
from p4desk.db.repositories import UNSIGNED_PURGE_BATCH, get_delivery, purge_unsigned, set_delivery_status_if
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
DECISION_BACKOFF_S: float = DECISION_LOCK_TTL_S + 5
START_ERRORS = (SQLAlchemyError, OSError, RedisError)  # transient infrastructure while starting a job
RECONCILE_MAX_REENQUEUES = 3  # reconciler re-enqueues that clear a kept result, per delivery ...
RECONCILE_COUNT_TTL_S = 86400  # ... per this window (a Redis counter, reconcile:{delivery_id})


class _DecisionInProgress(Exception):
    pass


async def _decision_locked(ctx: dict[str, Any], did: uuid.UUID) -> bool:
    redis = ctx.get("redis")
    return redis is not None and bool(await redis.exists(decision_lock_key(did)))


async def _claim(s: AsyncSession, ctx: dict[str, Any], did: uuid.UUID) -> datetime | None:
    """STARTABLE -> triaging; returns the claim token (new updated_at) or None if the row got further.
    Raises _DecisionInProgress (after rolling back) if a decision holds the row."""
    stmt = (
        update(WebhookDelivery)
        .where(WebhookDelivery.id == did, WebhookDelivery.status.in_(STARTABLE))
        .values(status=DeliveryStatus.triaging, updated_at=func.now())
        .returning(WebhookDelivery.updated_at)
    )
    token: datetime | None = (await s.execute(stmt)).scalar_one_or_none()
    if token is not None and await _decision_locked(ctx, did):  # row lock held: decide() cannot move it meanwhile
        await s.rollback()
        raise _DecisionInProgress
    await s.commit()
    return token


async def _finish(
    sm: async_sessionmaker[AsyncSession], did: uuid.UUID, status: DeliveryStatus, token: datetime
) -> bool:
    """triaging -> status, only if nothing wrote the row since this job's claim."""
    async with sm() as s:
        stmt = (
            update(WebhookDelivery)
            .where(
                WebhookDelivery.id == did,
                WebhookDelivery.status == DeliveryStatus.triaging,
                WebhookDelivery.updated_at == token,
            )
            .values(status=status, updated_at=func.now())
        )
        changed = bool(getattr(await s.execute(stmt), "rowcount", 0))
        await s.commit()
    return changed


async def triage_delivery(ctx: dict[str, Any], delivery_id: str, correlation_id: str | None = None) -> str:
    """`correlation_id` is the gateway's id (absent for reconciler re-enqueues and jobs queued before it existed)."""
    sm: async_sessionmaker[AsyncSession] = ctx["sessionmaker"]
    did = uuid.UUID(delivery_id)
    try_no: int = ctx.get("job_try", 1)
    if correlation_id:
        bind_correlation_id(correlation_id)  # the worker's own log lines carry the gateway's id too
    try:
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
            token = await _claim(s, ctx, did)
            if token is None:
                # awaiting_approval / escalated / resolved / healthy: someone already got further; never move it back
                log.info("triage_skipped", delivery_id=delivery_id, status=d.status.value)
                return d.status.value
    except _DecisionInProgress:
        log.info("triage_deferred_decision_in_progress", delivery_id=delivery_id, job_try=try_no)
        if try_no < MAX_TRIES:
            raise Retry(defer=DECISION_BACKOFF_S) from None
        return "decision_in_progress"
    except START_ERRORS as exc:
        log.error("triage_start_failed", delivery_id=delivery_id, job_try=try_no, error_type=type(exc).__name__)
        if try_no < MAX_TRIES:
            raise Retry(defer=try_no * RETRY_BACKOFF_S) from exc
        raise  # the row is still queued/triaging: the reconciler re-enqueues it (stale result cleared)
    try:
        async with asyncio.timeout(TRIAGE_TIMEOUT_S):
            status: DeliveryStatus = await ctx["run_triage"](did, correlation_id=correlation_id)
    except Exception as exc:
        log.error("triage_failed", delivery_id=delivery_id, job_try=try_no, error_type=type(exc).__name__)
        if try_no < MAX_TRIES:
            raise Retry(defer=try_no * RETRY_BACKOFF_S) from exc
        await _finish(sm, did, DeliveryStatus.failed, token)
        raise
    # Only if untouched since the claim: the graph may already have written its own status, or a decision moved it.
    await _finish(sm, did, status, token)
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


def reconcile_count_key(did: str) -> str:
    return f"reconcile:{did}"


async def _kept_result_clearable(redis: Any, did: str) -> tuple[bool, str]:
    """May a finished job's kept result be cleared for a re-enqueue? (allowed, reason)

    Only a success (the job ended, e.g. at `awaiting_approval`, and the API then died mid-decision) or a transient
    start error (START_ERRORS re-raised on the last try, the row never moved). Anything else, including arq's
    `max N retries exceeded` after every try killed the worker process, is a poison delivery: re-enqueueing it
    would crash workers again every few minutes, for good."""
    try:
        info = await Job(did, redis).result_info()
    except Exception as exc:  # unreadable result: never re-run blind
        return False, f"unreadable_result:{type(exc).__name__}"
    if info is None:
        return True, "result_gone"
    if info.success:
        return True, "success"
    if isinstance(info.result, START_ERRORS):
        return True, f"start_error:{type(info.result).__name__}"
    return False, f"job_failed:{type(info.result).__name__}"


async def _enqueue(redis: Any, did: str) -> str:
    """Enqueue under the delivery id: "enqueued", "live" (a job or in-progress marker exists: never touched) or
    "refused" (the caller marks the row `failed`).

    arq refuses while a job OR a finished job's kept result (3600 s) exists under that id. A kept result with no
    job and no in-progress marker is cleared and the enqueue retried only if `_kept_result_clearable` allows it,
    and at most RECONCILE_MAX_REENQUEUES times per delivery per RECONCILE_COUNT_TTL_S (a Redis counter)."""
    if await redis.enqueue_job("triage_delivery", did, _job_id=did) is not None:
        return "enqueued"
    if await redis.exists(job_key_prefix + did, in_progress_key_prefix + did):
        return "live"
    allowed, reason = await _kept_result_clearable(redis, did)
    if not allowed:
        log.error("reconcile_refused_failed_job", delivery_id=did, reason=reason)
        return "refused"
    key = reconcile_count_key(did)
    count = int(await redis.incr(key))
    if count == 1:
        await redis.expire(key, RECONCILE_COUNT_TTL_S)
    if count > RECONCILE_MAX_REENQUEUES:
        log.error("reconcile_refused_cap", delivery_id=did, reenqueues=count - 1, reason=reason)
        return "refused"
    await redis.delete(result_key_prefix + did)
    log.info("stale_job_result_cleared", delivery_id=did, reason=reason, reenqueue=count)
    return "enqueued" if await redis.enqueue_job("triage_delivery", did, _job_id=did) is not None else "live"


async def _mark_failed(sm: async_sessionmaker[AsyncSession], did: str, expected: DeliveryStatus) -> bool:
    """-> failed, only if the row still has the status the reconciler selected it with."""
    async with sm() as s:
        changed = await set_delivery_status_if(s, uuid.UUID(did), DeliveryStatus.failed, [expected])
        await s.commit()
    return changed


async def reconcile_queued(ctx: dict[str, Any]) -> int:
    """Rescue stuck deliveries; returns how many jobs were enqueued.

    - `queued` for > 60 s: re-enqueue (same _job_id, so an existing job makes it a no-op; a finished job's kept
      result is cleared first only if it records a success or a transient start error, see `_enqueue`). If the
      kept result records any other failure, or the per-delivery cap is reached, mark the row `failed`.
    - `triaging` with no status change for > job_timeout + 60 s (worker killed, Redis flushed, API died
      mid-decision): re-enqueue the same way; if a job still exists under that id, or the kept result is a
      failure (tries exhausted: a poison delivery), or the cap is reached, mark the row `failed`.
    Both `failed` writes apply only if the row still has the status it was selected with, so a concurrent status
    change is never overwritten.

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
        outcome = await _enqueue(ctx["redis"], did)
        if outcome == "enqueued":
            enqueued += 1
        elif outcome == "refused" and await _mark_failed(sm, did, DeliveryStatus.queued):
            log.error("queued_marked_failed", delivery_id=did)
    for did in stuck_ids:
        if await _enqueue(ctx["redis"], did) == "enqueued":
            enqueued += 1
        elif await _mark_failed(sm, did, DeliveryStatus.triaging):
            log.error("stuck_triaging_marked_failed", delivery_id=did)
    if enqueued:
        log.info("reconciled", count=enqueued)
    return enqueued


UNSIGNED_PURGE_MAX_ROUNDS = 20  # per cron run: at most 20 x UNSIGNED_PURGE_BATCH rows, the rest next hour


async def purge_unsigned_deliveries(ctx: dict[str, Any]) -> int:
    """Retention for posts whose signature failed (M-2): delete those older than UNSIGNED_RETENTION_DAYS and those
    past the newest UNSIGNED_RETENTION_MAX_ROWS (0 turns a rule off). Rows still in triage or awaiting approval
    are kept. Runs hourly."""
    settings = get_settings()
    days = settings.unsigned_retention_days
    older_than = datetime.now(UTC) - timedelta(days=days) if days > 0 else None
    keep = settings.unsigned_retention_max_rows if settings.unsigned_retention_max_rows > 0 else None
    if older_than is None and keep is None:
        return 0
    total = 0
    for _ in range(UNSIGNED_PURGE_MAX_ROUNDS):
        async with ctx["sessionmaker"]() as s:
            n = await purge_unsigned(s, older_than=older_than, keep_newest=keep)
        total += n
        if n < UNSIGNED_PURGE_BATCH:
            break
    if total:
        log.info("unsigned_deliveries_purged", count=total)
    return total


async def on_startup(ctx: dict[str, Any]) -> None:
    from p4desk.agent.runner import TriageRunner, default_deps

    configure_logging()
    settings = get_settings()
    enforce_config(settings)  # same refusal as the API (M-1): one .env serves both
    engine = make_engine(settings.database_url)
    ctx["engine"] = engine
    ctx["sessionmaker"] = make_sessionmaker(engine)
    deps = default_deps(settings, sessionmaker=ctx["sessionmaker"], redis=ctx["redis"])
    ctx["diagnostics"] = deps.diagnostics  # long-lived MCP children, opened on first use, closed in on_shutdown
    ctx["run_triage"] = TriageRunner(deps, settings.checkpoint_database_url).run_triage


async def on_shutdown(ctx: dict[str, Any]) -> None:
    from p4desk.agent.mcp_client import aclose_diagnostics

    try:
        await aclose_diagnostics(ctx.get("diagnostics"))
    finally:
        await ctx["engine"].dispose()


class WorkerSettings:
    functions: list[Any] = [triage_delivery]
    cron_jobs: list[Any] = [
        cron(reconcile_queued, second=0, run_at_startup=False),
        cron(purge_unsigned_deliveries, minute=17, second=30, run_at_startup=False),
    ]
    on_startup = on_startup
    on_shutdown = on_shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_tries = MAX_TRIES
    job_timeout = JOB_TIMEOUT_S
