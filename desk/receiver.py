"""Webhook receiver: verify the signature, store the delivery, queue the event once, answer at once.

Response codes (what the provider sees):
  200 queued / duplicate ignored   400 bad signature or bad JSON   413 body too large
  422 payload missing a field our handler needs
The handler itself runs later in the worker (desk/worker.py), so a slow or crashing handler never makes the
provider time out; its result is in the events table (state done / failed, with the error).
"""
import json
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.background import BackgroundTask

from desk.masking import is_sensitive_name, mask_cut
from desk.payload_schema import missing_fields
from desk.signatures import verify_github, verify_stripe
from desk.worker import process_one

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


async def read_limited(request: Request, limit: int = MAX_BODY_BYTES) -> tuple[bytes, bool]:
    """Read the body but stop after `limit` bytes, so a chunked upload cannot fill memory.
    Returns (body, too_large)."""
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            return bytes(data[:limit]), True
    return bytes(data), False


# A signature that matched but was too old (or too new) still proves who sent the body; it is kept whole so the
# verify_signature tool can re-check it later. Any other unverified body is anyone's input and is cut (L-11).
KEEP_WHOLE = {"timestamp_too_old", "timestamp_in_future"}


def unsigned_body(body: bytes, limit: int, keep_whole: bool = False) -> tuple[bytes, str | None]:
    """The bytes to store for a post nobody vouched for: at most `limit`, with a note when cut."""
    if keep_whole or len(body) <= limit:
        return body, None
    return body[:limit], f"unsigned body cut to {limit // 1024} KB for storage ({len(body):,} bytes received)"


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
        stored, note = unsigned_body(body, settings.max_unsigned_body_bytes, keep_whole=sig.reason in KEEP_WHOLE)
        return respond(request, provider=provider, body=stored, status=400,
                       result={"error": f"signature_{sig.reason}"}, started=started, note=note, **fields)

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
    if settings.demo_faults:  # remembered by event id, so a replay of the event fails the same way
        fault = request.headers.get(FAULT_HEADER)
        if fault in DEMO_FAULT_KINDS:
            db.register_fault(provider, event_id, fault)

    # Acknowledge first: the event is stored in the job queue, then the worker runs the handler.
    outcome = db.enqueue(provider, event_id, fields["event_type"], body.decode("utf-8"))
    if outcome == "duplicate":
        return respond(request, provider=provider, body=body, status=200, result={"status": "duplicate_ignored"},
                       started=started, note="duplicate", **fields)
    response = respond(request, provider=provider, body=body, status=200, result={"status": "queued"},
                       started=started, note="requeued after failure" if outcome == "requeued" else None, **fields)
    db.execute("UPDATE events SET delivery_id=? WHERE provider=? AND event_id=?",
               (int(response.headers["X-Desk-Delivery-Id"]), provider, event_id))
    # One job right after the 200 has been sent (usually this one); the worker loop handles anything left over.
    response.background = BackgroundTask(process_one, request.app)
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


def provider_signed(request: Request, provider: str, body: bytes) -> bool:
    """A post to a wrong path that still carries the provider's valid signature is the provider's own body, not
    anyone's input: it is kept whole, so the diagnosis can re-verify it (L-11 cuts only bodies nobody vouched for)."""
    settings = request.app.state.settings
    if provider == "stripe":
        sig = verify_stripe(body, request.headers.get("stripe-signature"), settings.stripe_secret)
    elif provider == "github":
        sig = verify_github(body, request.headers.get("x-hub-signature-256"), settings.github_secret)
    else:
        return False
    return sig.ok or sig.reason in KEEP_WHOLE


async def not_found(request: Request) -> JSONResponse:
    """Catch-all for POSTs to unknown paths: store them, because 'wrong endpoint URL' is a real incident."""
    started = time.perf_counter()
    body, _ = await read_limited(request)
    provider = guess_provider(request)
    stored, note = unsigned_body(body, request.app.state.settings.max_unsigned_body_bytes,
                                 keep_whole=provider_signed(request, provider, body))
    return respond(request, provider=provider, body=stored, status=404,
                   result={"error": "not_found", "path": request.url.path}, started=started, note=note)
