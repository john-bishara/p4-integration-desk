"""Burst test against a real server process: N signed Stripe webhooks, C in flight at a time.

    python scripts/burst.py            # 500 events, 50 concurrent
    python scripts/burst.py 1000 100

Starts uvicorn on a free port with a throw-away database, measures the time until each 200 arrives (the ack),
then waits until the worker has processed every event, and prints p50 / p95 / max ack and the drain time.
Also sends every event a second time to check that no order is created twice.
"""
import asyncio
import json
import os
import socket
import sqlite3
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from desk.signatures import sign_stripe  # noqa: E402

SECRET = "whsec_burst_test_only"
DRAIN_DEADLINE_S = 120  # fail instead of waiting forever if the worker stops


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def event(i: int) -> bytes:
    return json.dumps({"id": f"evt_burst_{i:05d}", "object": "event", "type": "payment_intent.succeeded",
                       "created": int(time.time()), "data": {"object": {
                           "id": f"pi_burst_{i:05d}", "object": "payment_intent", "amount": 4900,
                           "currency": "eur", "status": "succeeded"}}}).encode()


async def send_all(base: str, n: int, concurrency: int) -> tuple[list[float], list[str]]:
    gate = asyncio.Semaphore(concurrency)
    times: list[float] = []
    statuses: list[str] = []

    async def one(client: httpx.AsyncClient, i: int) -> None:
        body = event(i)
        headers = {"Content-Type": "application/json", "Stripe-Signature": sign_stripe(body, SECRET, int(time.time()))}
        async with gate:
            started = time.perf_counter()
            r = await client.post(f"{base}/webhooks/stripe", content=body, headers=headers)
            times.append((time.perf_counter() - started) * 1000)
            r.raise_for_status()
            statuses.append(r.json()["status"])

    async with httpx.AsyncClient(timeout=30) as client:
        await asyncio.gather(*[one(client, i) for i in range(n)])
    return times, statuses


def main() -> int:
    n = int(sys.argv[1]) if len(sys.argv) > 1 else 500
    concurrency = int(sys.argv[2]) if len(sys.argv) > 2 else 50
    port = free_port()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        db_path = str(Path(tmp) / "burst.db")
        env = {**os.environ, "DESK_DB": db_path, "STRIPE_WEBHOOK_SECRET": SECRET, "DEMO_FAULTS": "0"}
        server = subprocess.Popen([sys.executable, "-m", "uvicorn", "desk.app:create_app", "--factory",
                                   "--port", str(port), "--log-level", "warning"], cwd=ROOT, env=env)
        try:
            base = f"http://127.0.0.1:{port}"
            for _ in range(100):
                try:
                    httpx.get(f"{base}/health", timeout=1)
                    break
                except httpx.HTTPError:
                    time.sleep(0.1)
            started = time.perf_counter()
            acks, first = asyncio.run(send_all(base, n, concurrency))
            sent_s = time.perf_counter() - started
            _, resent = asyncio.run(send_all(base, n, concurrency))  # every event again: all must be duplicates
            db = sqlite3.connect(db_path)
            try:
                while db.execute("SELECT COUNT(*) FROM events WHERE state != 'done'").fetchone()[0]:
                    if time.perf_counter() - started > DRAIN_DEADLINE_S:
                        print(f"FAIL: jobs not done after {DRAIN_DEADLINE_S} s")
                        return 1
                    time.sleep(0.1)
                drained_s = time.perf_counter() - started
                orders = db.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            finally:
                db.close()
        finally:
            server.terminate()
            server.wait(10)
    q = statistics.quantiles(acks, n=100)
    print(f"{n} events, {concurrency} in flight: ack p50 {q[49]:.0f} ms, p95 {q[94]:.0f} ms, max {max(acks):.0f} ms")
    print(f"all {n} sent in {sent_s:.1f} s; every job done after {drained_s:.1f} s (includes the resend of all {n})")
    duplicates = resent.count("duplicate_ignored")
    print(f"first send: {first.count('queued')} queued; resend: {duplicates} of {n} duplicate_ignored")
    print(f"orders: {orders} (expected {n}: the resent copies were duplicates)")
    return 0 if orders == n and duplicates == n and first.count("queued") == n else 1


if __name__ == "__main__":
    sys.exit(main())
