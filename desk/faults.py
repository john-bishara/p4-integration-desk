"""Break-it panel: send a real request with one known fault through this app's own endpoints.

Everything goes in-process (ASGI transport), so nothing leaves the machine.
"""
import json
import time
import uuid

import httpx
from fastapi import FastAPI

from desk.demo_api import TOKEN_EXPIRED, TOKEN_NO_SCOPE, TOKEN_VALID
from desk.signatures import sign_github, sign_stripe
from desk.worker import drain

FAULTS: dict[str, str] = {
    "wrong_secret": "Stripe event signed with an old, rotated signing secret",
    "stale_timestamp": "Stripe event whose signature timestamp is 10 minutes old (replayed)",
    "token_expired": "API call with an expired access token (401)",
    "missing_scope": "API call with a token that lacks the orders:read scope (403)",
    "rate_limit": "Burst of 6 API calls in a few seconds (429 on the last)",
    "slow_handler": "Our handler takes longer than its time budget (200 to the provider, then the job fails)",
    "changed_payload": "Provider renamed a field our handler needs (amount -> amount_cents, 422)",
    "wrong_endpoint": "Webhook configured to /webhook/stripe instead of /webhooks/stripe (404)",
    "duplicate_delivery": "The same Stripe event delivered twice",
    "handler_crash": "Our handler throws an exception (200 to the provider, then the job fails)",
}

ROTATED_OLD_SECRET = "whsec_rotated_old_secret_demo"  # fake value used only to break things


def _client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://desk.internal", timeout=30)


def stripe_payment_event(event_id: str | None = None, **changes) -> dict:
    obj = {"id": f"pi_{uuid.uuid4().hex[:10]}", "object": "payment_intent", "amount": 4900, "currency": "eur",
           "status": "succeeded", "customer": "cus_demo42", "receipt_email": "customer@example.com"}
    obj.update(changes)
    return {"id": event_id or f"evt_{uuid.uuid4().hex[:14]}", "object": "event",
            "type": "payment_intent.succeeded", "created": int(time.time()), "data": {"object": obj}}


async def send_stripe(client: httpx.AsyncClient, secret: str, event: dict, *, ts: int | None = None,
                      path: str = "/webhooks/stripe", fault: str | None = None) -> httpx.Response:
    body = json.dumps(event).encode()
    headers = {"Content-Type": "application/json", "User-Agent": "Stripe/1.0 (+https://stripe.com/docs/webhooks)",
               "Stripe-Signature": sign_stripe(body, secret, ts or int(time.time()))}
    if fault:
        headers["X-Desk-Demo-Fault"] = fault
    return await client.post(path, content=body, headers=headers)


async def send_github(client: httpx.AsyncClient, secret: str, event: str, payload: dict) -> httpx.Response:
    body = json.dumps(payload).encode()
    return await client.post("/webhooks/github", content=body, headers={
        "Content-Type": "application/json", "User-Agent": "GitHub-Hookshot/7c1a2e9", "X-GitHub-Event": event,
        "X-GitHub-Delivery": str(uuid.uuid4()), "X-Hub-Signature-256": sign_github(body, secret)})


def _delivery_id(response: httpx.Response) -> int:
    return int(response.headers["X-Desk-Delivery-Id"])


async def inject(app: FastAPI, fault: str) -> int:
    """Send one faulty request and return the id of the delivery that shows the fault."""
    if fault not in FAULTS:
        raise ValueError(f"unknown fault {fault!r}")
    s = app.state.settings
    async with _client(app) as c:
        if fault == "wrong_secret":
            r = await send_stripe(c, ROTATED_OLD_SECRET, stripe_payment_event())
        elif fault == "stale_timestamp":
            r = await send_stripe(c, s.stripe_secret, stripe_payment_event(), ts=int(time.time()) - 600)
        elif fault == "token_expired":
            r = await c.get("/demo-api/v1/orders", headers={"Authorization": f"Bearer {TOKEN_EXPIRED}"})
        elif fault == "missing_scope":
            r = await c.get("/demo-api/v1/orders", headers={"Authorization": f"Bearer {TOKEN_NO_SCOPE}"})
        elif fault == "rate_limit":
            for _ in range(6):
                r = await c.get("/demo-api/v1/orders", headers={"Authorization": f"Bearer {TOKEN_VALID}"})
                if r.status_code == 429:
                    break
        elif fault == "slow_handler":
            r = await send_stripe(c, s.stripe_secret, stripe_payment_event(), fault="slow")
        elif fault == "changed_payload":
            event = stripe_payment_event()
            event["data"]["object"]["amount_cents"] = event["data"]["object"].pop("amount")
            r = await send_stripe(c, s.stripe_secret, event)
        elif fault == "wrong_endpoint":
            r = await send_stripe(c, s.stripe_secret, stripe_payment_event(), path="/webhook/stripe")
        elif fault == "duplicate_delivery":
            event = stripe_payment_event()
            await send_stripe(c, s.stripe_secret, event)
            r = await send_stripe(c, s.stripe_secret, event)
        else:  # handler_crash
            r = await send_stripe(c, s.stripe_secret, stripe_payment_event(), fault="crash")
    await drain(app)  # the worker normally runs right after the 200; make sure the job has finished
    delivery_id = _delivery_id(r)
    app.state.db.audit("demo", "fault_injected", f"delivery:{delivery_id}", {"fault": fault}, {"status": r.status_code})
    return delivery_id


async def send_healthy(app: FastAPI) -> list[int]:
    """A few normal deliveries so the log is not only failures."""
    s = app.state.settings
    ids = []
    async with _client(app) as c:
        ids.append(_delivery_id(await send_stripe(c, s.stripe_secret, stripe_payment_event())))
        ids.append(_delivery_id(await send_github(c, s.github_secret, "issues", {
            "action": "opened",
            # a fresh node id per send, as real events differ: the receiver dedupes identical signed bodies
            "issue": {"number": 12, "title": "Webhook test", "node_id": f"I_{uuid.uuid4().hex[:16]}"},
            "repository": {"full_name": "northwind/webhook-playground"}})))
        ids.append(_delivery_id(await c.get("/demo-api/v1/orders", headers={"Authorization": f"Bearer {TOKEN_VALID}"})))
    return ids
