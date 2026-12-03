"""The worker: takes events from the queue and runs the handler, after the provider already got its 200.

Why: a provider only waits a few seconds for an answer. If the business logic runs inside the request, a slow
database or a bug turns into timeouts and retries on the provider's side. Here the receiver only verifies,
stores and enqueues; the work happens here, with a lease so a crashed worker's job is picked up again. A failed
job is retried with backoff (the provider already got its 200 and will not re-send); after the last attempt it is
"dead" and shows up as a problem until a person replays it.
"""
import asyncio
import json
import logging
import time

from fastapi import FastAPI

from desk.db import Db, now_iso
from desk.masking import mask_cut

log = logging.getLogger("desk.worker")
LEASE_FACTOR = 3  # a lease lasts 3 x the handler time budget, so only a dead worker loses its job
MAX_ATTEMPTS = 5
RETRY_DELAYS_S = [10, 60, 300, 1800]  # wait before attempts 2, 3, 4 and 5


async def handle_event(db: Db, provider: str, event_type: str | None, payload: dict, fault: str | None) -> None:
    """Our business logic: record a paid order once. Demo faults make it slow or crash on purpose."""
    if fault == "slow":
        await asyncio.sleep(30)
    if fault == "crash":
        order: dict = {"id": payload.get("id"), "lines": []}
        _ = order["shipping_address"]  # a realistic handler bug: KeyError: 'shipping_address'
    if provider == "stripe" and event_type == "payment_intent.succeeded":
        obj = payload["data"]["object"]
        # INSERT OR IGNORE keyed by event id: running the same event twice (after a crash) still makes one order.
        db.execute("INSERT OR IGNORE INTO orders (event_id, payment_intent, amount, currency, created_at) "
                   "VALUES (?,?,?,?,?)", (payload["id"], obj.get("id"), obj.get("amount"), obj.get("currency"),
                                          now_iso()))


async def process_one(app: FastAPI, now: float | None = None) -> bool:
    """Claim and run one job. Returns False when no job is due. `now` is only passed by tests (a fixed clock)."""
    db, settings = app.state.db, app.state.settings
    now = time.time() if now is None else now
    job = db.claim_next(lease_s=settings.handler_timeout_s * LEASE_FACTOR, now=now)
    if job is None:
        return False
    provider, event_id = job["provider"], job["event_id"]
    fault = db.injected_fault(provider, event_id) if settings.demo_faults else None
    try:
        payload = json.loads(job["payload"])
        await asyncio.wait_for(handle_event(db, provider, job["event_type"], payload, fault),
                               settings.handler_timeout_s)
        state, error, not_before = "done", None, None
    except asyncio.TimeoutError:
        error = f"TimeoutError: the handler gave no result within {settings.handler_timeout_s} s"
        state, not_before = _failure(job["tries"], now)
    except Exception as exc:  # the handler crashed; exception text can quote payload values, so it is masked
        error = f"{type(exc).__name__}: {mask_cut(str(exc), 300)}"
        state, not_before = _failure(job["tries"], now)
    recorded = db.finish_job(job, state, error, not_before)
    # read again: the receiver links the delivery just after enqueueing, so the claimed row may not have it yet
    delivery_id = (db.job(provider, event_id) or {}).get("delivery_id") or job["delivery_id"]
    db.audit("worker", f"job_{state}" if recorded else "job_result_discarded", f"delivery:{delivery_id}",
             {"provider": provider, "event_id": event_id, "attempt": job["attempts"]}, {"error": error})
    return True


def _failure(tries: int, now: float) -> tuple[str, float | None]:
    """Retry with backoff; after the last attempt the job is dead and needs a person (replay)."""
    if tries >= MAX_ATTEMPTS:
        return "dead", None
    return "failed", now + RETRY_DELAYS_S[min(tries, len(RETRY_DELAYS_S)) - 1]


async def drain(app: FastAPI, max_jobs: int = 10_000, now: float | None = None) -> int:
    """Process the jobs that are due (used after each step by the eval runner, by inject() and by tests)."""
    done = 0
    while done < max_jobs and await process_one(app, now=now):
        done += 1
    return done


async def run_forever(app: FastAPI, stop: asyncio.Event, idle_s: float = 0.5) -> None:
    """Background loop started with the app: picks up anything left behind, e.g. after a crash and restart."""
    while not stop.is_set():
        try:
            if not await process_one(app):
                await asyncio.wait_for(stop.wait(), idle_s)
        except asyncio.TimeoutError:
            continue
        except Exception:  # keep the loop alive; the job's lease expires and it is retried
            log.exception("worker loop error")
            await asyncio.sleep(idle_s)
