"""A pretend SaaS REST API ("Acme Orders API") that customers call with a bearer token.

It exists so the desk has realistic 401 / 403 / 429 API errors to diagnose. Tokens are fake demo
values, not secrets. Every call is stored as a delivery of kind 'api_call'.
"""
import hashlib
import hmac
import json
import time
from collections import defaultdict, deque
from dataclasses import dataclass

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from desk.receiver import headers_for_storage

router = APIRouter()

# Fake demo tokens with neutral names, so nothing about a token's state leaks into the stored record.
TOKEN_VALID, TOKEN_EXPIRED, TOKEN_NO_SCOPE = "acme_k3v9q2", "acme_p8x1m4", "acme_t5r7w0"
DEMO_TOKENS: dict[str, tuple[list[str], bool]] = {  # token -> (scopes, expired)
    TOKEN_VALID: (["orders:read"], False),
    TOKEN_EXPIRED: (["orders:read"], True),
    TOKEN_NO_SCOPE: ([], False),
}
RATE_LIMIT = 5          # requests ...
RATE_WINDOW_S = 10.0    # ... per window, per token


@dataclass
class RateLimiter:
    limit: int = RATE_LIMIT
    window: float = RATE_WINDOW_S

    def __post_init__(self):
        self.hits: dict[str, deque] = defaultdict(deque)

    def allow(self, key: str, now: float | None = None) -> tuple[bool, int]:
        """Sliding window. Returns (allowed, seconds until a slot frees up)."""
        now = time.monotonic() if now is None else now
        if len(self.hits) > 10_000:  # forget idle keys so memory cannot grow without limit
            for k in [k for k, q in self.hits.items() if not q or now - q[-1] >= self.window]:
                del self.hits[k]
        q = self.hits[key]
        while q and now - q[0] >= self.window:
            q.popleft()
        if len(q) >= self.limit:
            return False, max(1, int(self.window - (now - q[0])) + 1)
        q.append(now)
        return True, 0


def fingerprint(token: str, key: str) -> str:
    """A short, keyed one-way id for a token: shows whether two calls used the same token, never which one."""
    return "tok_" + hmac.new(key.encode(), token.encode(), hashlib.sha256).hexdigest()[:12]


def _check(request: Request, required_scope: str) -> tuple[int, dict, dict, str]:
    """Return (status, body, extra headers, token fingerprint)."""
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return 401, {"error": "missing_token", "message": "No bearer token sent."}, \
            {"WWW-Authenticate": 'Bearer realm="acme"'}, "none"
    token = auth[7:].strip()
    if token not in DEMO_TOKENS:
        return 401, {"error": "invalid_token", "message": "Token not recognised."}, \
            {"WWW-Authenticate": 'Bearer error="invalid_token"'}, fingerprint(token, request.app.state.settings.session_secret)
    scopes, expired = DEMO_TOKENS[token]
    if expired:
        return 401, {"error": "token_expired", "message": "The access token expired."}, \
            {"WWW-Authenticate": 'Bearer error="invalid_token", error_description="expired"'}, fingerprint(token, request.app.state.settings.session_secret)
    if required_scope not in scopes:
        return 403, {"error": "insufficient_scope", "required": required_scope, "granted": scopes}, {}, fingerprint(token, request.app.state.settings.session_secret)
    allowed, retry_after = request.app.state.api_limiter.allow(token)
    if not allowed:
        return 429, {"error": "rate_limited", "limit": f"{RATE_LIMIT} per {int(RATE_WINDOW_S)}s"}, \
            {"Retry-After": str(retry_after)}, fingerprint(token, request.app.state.settings.session_secret)
    return 200, {"orders": [{"id": "ord_1001", "status": "paid"}, {"id": "ord_1002", "status": "pending"}]}, {}, fingerprint(token, request.app.state.settings.session_secret)


@router.get("/demo-api/v1/orders")
async def list_orders(request: Request):
    started = time.perf_counter()
    status, body, headers, token_ref = _check(request, "orders:read")
    db = request.app.state.db
    delivery_id = db.add_delivery(
        provider="demo_api", kind="api_call", method="GET", path=request.url.path,
        headers_json=json.dumps(headers_for_storage(request)), body=b"",
        status_code=status, response_body=json.dumps({**body, "_headers": headers}),
        latency_ms=round((time.perf_counter() - started) * 1000, 1), note=f"key_fp={token_ref}",
    )
    db.audit("system", "api_call_received", f"delivery:{delivery_id}", {"path": request.url.path, "key_fp": token_ref},
             {"status": status})
    return JSONResponse(body, status_code=status, headers={**headers, "X-Desk-Delivery-Id": str(delivery_id)})
