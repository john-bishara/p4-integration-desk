"""Webhook receiver: verify the signature, store the delivery, run the handler once per event.

Response codes (what the provider sees):
  200 processed / duplicate ignored   400 bad signature or bad JSON   413 body too large
  422 payload missing a field our handler needs   500 handler crashed   504 handler too slow
"""
import asyncio
import json
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from desk.masking import is_sensitive_name, mask_cut
from desk.payload_schema import missing_fields
from desk.signatures import verify_github, verify_stripe

MAX_BODY_BYTES = 1_000_000
FAULT_HEADER = "x-desk-demo-fault"
DEMO_FAULT_KINDS = {"slow", "crash"}  # demo only; never stored with the delivery (see injected_faults)
router = APIRouter()


def headers_for_storage(request: Request) -> dict:
    keep = {}
    for key, value in request.headers.items():
        if key.lower() == FAULT_HEADER:
            continue
        if is_sensitive_name(key):
            value = "[REDACTED]"
        keep[key.lower()] = value
    return keep


def respond(request: Request, *, provider: str, body: bytes, status: int, result: dict, started: float,
            kind: str = "webhook", **fields) -> JSONResponse:
    """Store the delivery (always, even on failure) and return the response."""
    db = request.app.state.db
    delivery_id = db.add_delivery(
        provider=provider, kind=kind, method=request.method, path=request.url.path,
        headers_json=json.dumps(headers_for_storage(request)), body=body,
        status_code=status, response_body=json.dumps(result),
        latency_ms=round((time.perf_counter() - started) * 1000, 1), **fields,
    )
    db.audit("system", f"{kind}_received", f"delivery:{delivery_id}", {"provider": provider, "path": request.url.path},
             {"status": status, **({"error": result["error"]} if "error" in result else {})})
    return JSONResponse(result, status_code=status, headers={"X-Desk-Delivery-Id": str(delivery_id)})


async def handle_event(provider: str, event_type: str | None, payload: dict, fault: str | None) -> None:
    """Our business logic stand-in. Demo faults make it slow or crash on purpose."""
    if fault == "slow":
        await asyncio.sleep(30)
    if fault == "crash":
        order: dict = {"id": payload.get("id"), "lines": []}
        _ = order["shipping_address"]  # a realistic handler bug: KeyError: 'shipping_address'


async def read_limited(request: Request, limit: int = MAX_BODY_BYTES) -> tuple[bytes, bool]:
    """Read the body but stop after `limit` bytes, so a chunked upload cannot fill memory.
    Returns (body, too_large)."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            return bytes(data[:limit]), True
    return bytes(data), False


async def receive(request: Request, provider: str) -> JSONResponse:
    started = time.perf_counter()
    settings = request.app.state.settings
    declared = request.headers.get("content-length", "")
    if declared.isascii() and declared.isdigit() and int(declared) > MAX_BODY_BYTES:
        return respond(request, provider=provider, body=b"", status=413, result={"error": "payload_too_large"},
                       started=started, note="rejected on Content-Length before reading")
    body, too_large = await read_limited(request)
    if too_large:
        return respond(request, provider=provider, body=mask_cut(body.decode("utf-8", errors="replace"), 1000).encode(), status=413,
                       result={"error": "payload_too_large"}, started=started, note="body truncated to 1 KB")

    if provider == "stripe":
        sig = verify_stripe(body, request.headers.get("stripe-signature"), settings.stripe_secret)
    else:
        sig = verify_github(body, request.headers.get("x-hub-signature-256"), settings.github_secret)
    fields = {"sig_ok": int(sig.ok), "sig_reason": sig.reason}
    if not sig.ok:
        return respond(request, provider=provider, body=body, status=400,
                       result={"error": f"signature_{sig.reason}"}, started=started, **fields)

    try:
        payload = json.loads(body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("not an object")
    except (UnicodeDecodeError, ValueError):
        return respond(request, provider=provider, body=body, status=400, result={"error": "invalid_json"},
                       started=started, **fields)

    if provider == "stripe":
        event_id, event_type = payload.get("id"), payload.get("type")
    else:
        event_id, event_type = request.headers.get("x-github-delivery"), request.headers.get("x-github-event")
    if not isinstance(event_id, str) or not event_id:
        return respond(request, provider=provider, body=body, status=400, result={"error": "missing_event_id"},
                       started=started, **fields)
    fields.update(event_id=event_id, event_type=event_type if isinstance(event_type, str) else None)

    missing = missing_fields(provider, event_type, payload)
    if missing:
        return respond(request, provider=provider, body=body, status=422,
                       result={"error": "payload_schema_mismatch", "missing": missing}, started=started, **fields)

    db = request.app.state.db
    # Demo faults are looked up before the claim, so a failing lookup can never leave an event claimed.
    fault = None
    if settings.demo_faults:  # remembered by event id, so a replay of the event fails the same way
        fault = request.headers.get(FAULT_HEADER)
        if fault in DEMO_FAULT_KINDS:
            db.register_fault(provider, event_id, fault)
        else:
            fault = db.injected_fault(provider, event_id)
    # Claim the event first (atomic insert) so two concurrent copies cannot both be processed.
    claim_key = event_id
    if not db.mark_processed(provider, claim_key, 0):
        return respond(request, provider=provider, body=body, status=200, result={"status": "duplicate_ignored"},
                       started=started, note="duplicate", **fields)

    done = False
    try:
        await asyncio.wait_for(handle_event(provider, event_type, payload, fault), settings.handler_timeout_s)
        done = True
    except asyncio.TimeoutError:
        return respond(request, provider=provider, body=body, status=504, result={"error": "handler_timeout"},
                       started=started, **fields)
    except Exception as exc:  # the handler crashed
        return respond(request, provider=provider, body=body, status=500,
                       result={"error": "handler_error", "detail": mask_cut(f"{type(exc).__name__}: {exc}", 200)},
                       started=started, **fields)
    finally:
        if not done:  # timeout, crash or cancellation: release the claim so the provider's retry is processed
            db.execute("DELETE FROM processed_events WHERE provider=? AND event_id=?", (provider, claim_key))

    response = respond(request, provider=provider, body=body, status=200, result={"status": "processed"},
                       started=started, **fields)
    db.execute("UPDATE processed_events SET delivery_id=? WHERE provider=? AND event_id=?",
               (int(response.headers["X-Desk-Delivery-Id"]), provider, claim_key))
    return response


@router.post("/webhooks/stripe")
async def stripe_webhook(request: Request):
    return await receive(request, "stripe")


@router.post("/webhooks/github")
async def github_webhook(request: Request):
    return await receive(request, "github")


def guess_provider(request: Request) -> str:
    if "stripe-signature" in request.headers:
        return "stripe"
    if "x-github-event" in request.headers:
        return "github"
    return "unknown"


async def not_found(request: Request) -> JSONResponse:
    """Catch-all for POSTs to unknown paths: store them, because 'wrong endpoint URL' is a real incident."""
    started = time.perf_counter()
    body, _ = await read_limited(request)
    return respond(request, provider=guess_provider(request), body=body, status=404,
                   result={"error": "not_found", "path": request.url.path}, started=started)
