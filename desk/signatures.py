"""Webhook signature checks for GitHub and Stripe.

Both providers sign the raw request body with HMAC-SHA256 and a shared secret.
- GitHub:  header `X-Hub-Signature-256: sha256=<hex>`, signed bytes = body.
- Stripe:  header `Stripe-Signature: t=<unix>,v1=<hex>[,v1=...]`, signed bytes = "<t>." + body,
           and the timestamp must be within 300 s of now (either way) to stop replays.
Comparisons use hmac.compare_digest so the time taken does not leak how many characters matched.
"""
import hashlib
import hmac
import time
from dataclasses import dataclass

STRIPE_TOLERANCE_SECONDS = 300


@dataclass(frozen=True)
class SigResult:
    ok: bool
    reason: str  # ok | missing_header | malformed_header | mismatch | timestamp_too_old | timestamp_in_future


def _hmac_hex(secret: str, message: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), message, hashlib.sha256).hexdigest()


def sign_github(body: bytes, secret: str) -> str:
    return "sha256=" + _hmac_hex(secret, body)


def verify_github(body: bytes, header: str | None, secret: str) -> SigResult:
    if not header:
        return SigResult(False, "missing_header")
    if not header.startswith("sha256="):
        return SigResult(False, "malformed_header")
    expected = sign_github(body, secret)
    if hmac.compare_digest(expected.encode(), header.strip().encode()):
        return SigResult(True, "ok")
    return SigResult(False, "mismatch")


def sign_stripe(body: bytes, secret: str, timestamp: int) -> str:
    return f"t={timestamp},v1=" + _hmac_hex(secret, f"{timestamp}.".encode() + body)


def _parse_stripe_header(header: str) -> tuple[int, list[str]] | None:
    """Return (timestamp, [v1 signatures]) or None if the header is malformed."""
    timestamp = None
    v1: list[str] = []
    for part in header.split(","):
        key, sep, value = part.strip().partition("=")
        if not sep:
            return None
        if key == "t":
            if not (value.isascii() and value.isdigit()):
                return None
            timestamp = int(value)
        elif key == "v1":
            v1.append(value)
    if timestamp is None or not v1:
        return None
    return timestamp, v1


def verify_stripe(body: bytes, header: str | None, secret: str, now: int | None = None,
                  tolerance: int = STRIPE_TOLERANCE_SECONDS) -> SigResult:
    if not header:
        return SigResult(False, "missing_header")
    parsed = _parse_stripe_header(header)
    if parsed is None:
        return SigResult(False, "malformed_header")
    timestamp, candidates = parsed
    expected = _hmac_hex(secret, f"{timestamp}.".encode() + body).encode()
    matched = False
    for candidate in candidates:  # check every v1 so timing does not reveal which one matched
        if hmac.compare_digest(expected, candidate.encode()):
            matched = True
    if not matched:
        return SigResult(False, "mismatch")
    now = int(time.time()) if now is None else now
    if now - timestamp > tolerance:
        return SigResult(False, "timestamp_too_old")
    if timestamp - now > tolerance:  # signed "in the future" would otherwise stay valid for ever
        return SigResult(False, "timestamp_in_future")
    return SigResult(True, "ok")
