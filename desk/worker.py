"""The worker: takes events from the queue and runs the handler, after the provider already got its 200.

Why: a provider only waits a few seconds for an answer. If the business logic runs inside the request, a slow
database or a bug turns into timeouts and retries on the provider's side. Here the receiver only verifies,
stores and enqueues; the work happens here, with a lease so a crashed worker's job is picked up again.
"""
import asyncio
import json
import logging

from fastapi import FastAPI

from desk.db import Db, now_iso

log = logging.getLogger("desk.worker")
LEASE_FACTOR = 3  # a lease lasts 3 x the handler timeout, so only a dead worker loses its job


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


async def process_one(app: FastAPI) -> bool:
    """Claim and run one job. Returns False when the queue is empty."""
    db, settings = app.state.db, app.state.settings
    job = db.claim_next(lease_s=settings.handler_timeout_s * LEASE_FACTOR)
    if job is None:
        return False
    provider, event_id = job["provider"], job["event_id"]
    fault = db.injected_fault(provider, event_id) if settings.demo_faults else None
    try:
        payload = json.loads(job["payload"])
        await asyncio.wait_for(handle_event(db, provider, job["event_type"], payload, fault),
                               settings.handler_timeout_s)
        state, error = "done", None
    except asyncio.TimeoutError:
        state, error = "failed", f"TimeoutError: the handler gave no result within {settings.handler_timeout_s} s"
    except Exception as exc:  # the handler crashed
        state, error = "failed", f"{type(exc).__name__}: {exc}"[:300]
    db.finish_job(provider, event_id, state, error)
    db.audit("worker", f"job_{state}", f"delivery:{job['delivery_id']}",
             {"provider": provider, "event_id": event_id, "attempt": job["attempts"]}, {"error": error})
    return True


async def drain(app: FastAPI, max_jobs: int = 10_000) -> int:
    """Process jobs until the queue is empty (used after each request, by tests and by the eval runner)."""
    done = 0
    while done < max_jobs and await process_one(app):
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
