"""Healthy-delivery short-circuit: a cheap rules check the worker runs before the triage graph.

"Healthy" means: NONE of the known failure signals below is present. This is a list of known signals (a
deny-list), not proof of health: a failure shape it does not recognise is filed as `healthy` and skips triage,
where Claude (which reads the whole payload) might have escalated it. Most signals mirror a fact the graph's
`extract` node or the provider inspector derives (same helpers, imported read-only), so anything the rules
classifier or the diagnostic tools act on still goes through triage; the payload-shape signals below add common
API error bodies on top:

- `signature_invalid`: signature_valid is false, or signature_reason is anything but "ok"/unset. Stripe's
  timestamp window (`hmac_tolerance_s`) is part of verification, so a stale or future timestamp lands here.
- `upstream_status_error`: the upstream status (payload `simulated_response_status` if it is an HTTP status,
  else the stored ack status; ruling R2) is >= 400.
- `simulated_status_unparseable`: `simulated_response_status` is present but not an HTTP status.
- `payload_error`: the payload carries a non-empty `error` or `message` (extract's error summary).
- `payload_errors` / `payload_detail` / `payload_error_description`: a non-empty top-level `errors` (GraphQL and
  many REST APIs), `detail` (RFC 7807 problem details) or `error_description` (OAuth).
- `payload_status_error`: a top-level int `status` or `status_code` (not a bool) of 400 or more.
- `retry_after` / `rate_limit_exhausted`: a Retry-After header (the rules call that rate_limited even without
  a 429), or x-ratelimit-remaining of 0.
- `missing_oauth_scope`: x-accepted-oauth-scopes names a scope that x-oauth-scopes lacks.
- `endpoint_url`: the payload names an endpoint, which only the network probe can check (expired TLS etc.).
- `payload_not_object`: the stored payload is not a JSON object.

Provider event types (e.g. Stripe `invoice.payment_failed`) are NOT a signal: such an event is a successful
delivery about a business event, and nothing in the triage path reads the event type.
"""

from __future__ import annotations

from typing import Any

from p4desk.agent.nodes import as_status, error_summary
from p4desk.db.models import WebhookDelivery

OK_REASONS = (None, "ok")
_EMPTY: tuple[Any, ...] = (None, "", {}, [])
_PAYLOAD_SIGNALS = (
    ("errors", "payload_errors"),
    ("detail", "payload_detail"),
    ("error_description", "payload_error_description"),
)


def _error_code(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 400


def _scopes(value: Any) -> set[str]:
    if not isinstance(value, str):
        return set()
    return {s.strip() for s in value.replace(" ", ",").split(",") if s.strip()}


def failure_signals(
    *,
    signature_valid: bool,
    signature_reason: str | None,
    http_status: int | None,
    headers: Any,
    payload: Any,
) -> list[str]:
    """Names of the failure signals present; an empty list means healthy."""
    signals: list[str] = []
    if signature_valid is not True or signature_reason not in OK_REASONS:
        signals.append("signature_invalid")
    if not isinstance(payload, dict):
        return [*signals, "payload_not_object"]
    raw_sim = payload.get("simulated_response_status")
    simulated = as_status(raw_sim)
    if raw_sim is not None and simulated is None:
        signals.append("simulated_status_unparseable")
    upstream = simulated if simulated is not None else as_status(http_status)
    if upstream is not None and upstream >= 400:
        signals.append("upstream_status_error")
    if error_summary(payload) is not None:
        signals.append("payload_error")
    for key, name in _PAYLOAD_SIGNALS:
        if payload.get(key) not in _EMPTY:
            signals.append(name)
    if any(_error_code(payload.get(key)) for key in ("status", "status_code")):
        signals.append("payload_status_error")
    if "endpoint_url" in payload:
        signals.append("endpoint_url")
    h = {str(k).lower(): v for k, v in headers.items()} if isinstance(headers, dict) else {}
    if h.get("retry-after") not in (None, ""):
        signals.append("retry_after")
    if str(h.get("x-ratelimit-remaining", "")).strip() == "0":
        signals.append("rate_limit_exhausted")
    need = _scopes(h.get("x-accepted-oauth-scopes"))
    if need and not need <= _scopes(h.get("x-oauth-scopes")):
        signals.append("missing_oauth_scope")
    return signals


def delivery_failure_signals(d: WebhookDelivery) -> list[str]:
    return failure_signals(
        signature_valid=d.signature_valid,
        signature_reason=d.signature_reason,
        http_status=d.http_status,
        headers=d.headers,
        payload=d.payload,
    )
