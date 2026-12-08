"""Ack-then-queue (AC P): crash safety, exactly-once side effects, duplicate storms and a burst."""
import asyncio
import json
import statistics
import time

import httpx

from desk.app import create_app
from desk.signatures import sign_stripe
from desk.worker import LEASE_FACTOR, MAX_ATTEMPTS, RETRY_DELAYS_S, drain, handle_event
from tests.conftest import STRIPE_SECRET, stripe_event


def _signed(event: dict) -> tuple[bytes, dict]:
    body = json.dumps(event).encode()
    return body, {"Content-Type": "application/json", "Stripe-Signature": sign_stripe(body, STRIPE_SECRET,
                                                                                     int(time.time()))}


def _orders(app, event_id: str) -> int:
    return app.state.db.one("SELECT COUNT(*) n FROM orders WHERE event_id=?", (event_id,))["n"]


def test_crash_between_claim_and_completion_does_not_lose_the_event(settings):
    """A worker claims a job, runs the side effect, then the process dies before marking it done.
    A fixed clock (`now=`) makes the lease expiry exact instead of sleeping."""
    t0 = 1_000_000.0
    lease = settings.handler_timeout_s * LEASE_FACTOR
    app = create_app(settings)
    event = stripe_event("evt_crash1")
    app.state.db.enqueue("stripe", "evt_crash1", "payment_intent.succeeded", json.dumps(event))
    job = app.state.db.claim_next(lease_s=lease, now=t0)
    asyncio.run(handle_event(app.state.db, "stripe", job["event_type"], json.loads(job["payload"]), None))
    app.state.db.conn.close()  # the process dies here: the job is still 'processing'

    restarted = create_app(settings)  # same database file
    assert asyncio.run(drain(restarted, now=t0 + lease - 1)) == 0  # lease still live: nobody steals the job
    assert asyncio.run(drain(restarted, now=t0 + lease + 1)) == 1  # lease expired: the job is picked up again
    job = restarted.state.db.job("stripe", "evt_crash1")
    assert job["state"] == "done" and job["attempts"] == 2
    assert _orders(restarted, "evt_crash1") == 1  # ran twice, one order: the handler is idempotent


def test_failed_job_is_retried_with_backoff_then_dead(app):
    """The provider already got its 200 and will not re-send, so the worker retries by itself."""
    t = 2_000_000.0
    app.state.settings.demo_faults = True
    app.state.db.register_fault("stripe", "evt_retry", "crash")
    app.state.db.enqueue("stripe", "evt_retry", "payment_intent.succeeded", json.dumps(stripe_event("evt_retry")))
    for attempt, delay in enumerate(RETRY_DELAYS_S, start=1):
        assert asyncio.run(drain(app, now=t)) == 1
        job = app.state.db.job("stripe", "evt_retry")
        assert job["state"] == "failed" and job["attempts"] == attempt
        assert job["not_before"] == t + delay and "KeyError" in job["last_error"]
        assert asyncio.run(drain(app, now=t + delay - 1)) == 0  # not due yet
        t += delay
    assert asyncio.run(drain(app, now=t)) == 1  # the last attempt
    job = app.state.db.job("stripe", "evt_retry")
    assert job["state"] == "dead" and job["attempts"] == MAX_ATTEMPTS
    assert asyncio.run(drain(app, now=t + 10**6)) == 0  # dead jobs wait for a person
    # A replay gives it a fresh go: the full set of retries again, not one last attempt.
    payload = json.dumps(stripe_event("evt_retry"))
    assert app.state.db.enqueue("stripe", "evt_retry", "payment_intent.succeeded", payload) == "requeued"
    job = app.state.db.job("stripe", "evt_retry")
    assert job["last_error"] is None and job["tries"] == 0
    assert asyncio.run(drain(app, now=t)) == 1  # still broken
    job = app.state.db.job("stripe", "evt_retry")
    assert job["state"] == "failed" and job["tries"] == 1 and job["not_before"] == t + RETRY_DELAYS_S[0]
    assert job["attempts"] == MAX_ATTEMPTS + 1  # the fence counter keeps counting
    app.state.db.execute("DELETE FROM injected_faults")  # the bug is fixed
    assert asyncio.run(drain(app, now=t + RETRY_DELAYS_S[0])) == 1
    assert app.state.db.job("stripe", "evt_retry")["state"] == "done"


def test_late_result_from_a_worker_that_lost_its_lease_is_discarded(app):
    db = app.state.db
    db.enqueue("stripe", "evt_fence", "payment_intent.succeeded", json.dumps(stripe_event("evt_fence")))
    slow = db.claim_next(lease_s=5, now=100.0)
    fresh = db.claim_next(lease_s=5, now=106.0)  # the first worker's lease ran out: taken over
    assert fresh["attempts"] == 2
    assert db.finish_job(slow, "failed", "TimeoutError: late") is False  # fenced off
    assert db.finish_job(fresh, "done") is True
    assert db.job("stripe", "evt_fence")["state"] == "done"


def test_provider_retry_after_failure_requeues_and_duplicate_after_success_does_not(client, app):
    body, headers = _signed(stripe_event("evt_r1"))
    app.state.db.register_fault("stripe", "evt_r1", "crash")
    app.state.settings.demo_faults = True
    assert client.post("/webhooks/stripe", content=body, headers=headers).json() == {"status": "queued"}
    assert app.state.db.job("stripe", "evt_r1")["state"] == "failed"
    app.state.db.execute("DELETE FROM injected_faults")  # the bug is fixed
    assert client.post("/webhooks/stripe", content=body, headers=headers).json() == {"status": "queued"}
    assert app.state.db.job("stripe", "evt_r1")["state"] == "done"
    assert client.post("/webhooks/stripe", content=body, headers=headers).json() == {"status": "duplicate_ignored"}
    assert _orders(app, "evt_r1") == 1


def test_duplicate_storm_makes_one_order(app):
    """50 copies of the same event at once: one is queued, 49 are duplicates, one order row."""
    body, headers = _signed(stripe_event("evt_storm"))

    async def storm():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            return await asyncio.gather(*[c.post("/webhooks/stripe", content=body, headers=headers)
                                          for _ in range(50)])

    statuses = [r.json()["status"] for r in asyncio.run(storm())]
    assert statuses.count("queued") == 1 and statuses.count("duplicate_ignored") == 49
    assert _orders(app, "evt_storm") == 1


def test_burst_is_acknowledged_fast_and_fully_processed(app):
    """300 different events at once. The ack time (stored per delivery) stays low; every job ends 'done'."""
    async def burst():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as c:
            sends = []
            for i in range(300):
                body, headers = _signed(stripe_event(f"evt_burst_{i}"))
                sends.append(c.post("/webhooks/stripe", content=body, headers=headers))
            return await asyncio.gather(*sends)

    responses = asyncio.run(burst())
    asyncio.run(drain(app))  # the server's worker loop would do this; tests run without the loop
    assert all(r.status_code == 200 for r in responses)
    acks = [r["latency_ms"] for r in app.state.db.all("SELECT latency_ms FROM deliveries")]
    p95 = statistics.quantiles(acks, n=20)[-1]
    # All 300 arrive in the same instant on one event loop, so the last ones wait for the first: this is a
    # regression guard, not the published number (scripts/burst.py measures a real server).
    assert p95 < 3000, f"p95 ack {p95} ms"
    assert app.state.db.one("SELECT COUNT(*) n FROM events WHERE state='done'")["n"] == 300
    assert app.state.db.one("SELECT COUNT(*) n FROM orders")["n"] == 300
