"""Allowlist redaction for webhook bodies: show what we know is safe, hide everything else by default.

The regex masker (masking.py) is a blocklist: it only hides formats it knows. That is fine for free text, but a
new secret format in a new field would slip through. So payloads are redacted field by field:
- SHOWN_KEYS: ids, types, states, amounts and other structural fields. Shown (strings still pass the masker).
- FREE_TEXT_KEYS: human-written text (descriptions, titles, messages). Shown through the masker, because it is
  often the evidence (and where prompt injections hide).
- Every other string value: replaced by "[hidden: N chars, #abc123]". The short hash lets you see that two
  values are equal without seeing either. Numbers, booleans and nulls are kept; key names are always kept, so
  a renamed field (amount -> amount_cents) is still visible.
Bodies that are not JSON fall back to the regex masker.
"""
import hashlib
import json

from desk.masking import is_sensitive_name, mask

SHOWN_KEYS = {
    # common
    "id", "object", "type", "event", "action", "status", "state", "created", "created_at", "updated_at",
    "livemode", "api_version", "currency", "amount", "amount_received", "amount_capturable", "amount_paid",
    "amount_due", "number", "url", "html_url", "ref", "before", "after", "full_name", "private", "default_branch",
    "pending_webhooks", "request", "idempotency_key", "data", "previous_attributes", "lines", "count",
    # stripe objects
    "customer", "payment_intent", "charge", "invoice", "subscription", "payment_method", "capture_method",
    "confirmation_method", "cancellation_reason", "failure_code", "decline_code", "outcome", "network_status",
    "risk_level", "paid", "refunded", "captured", "attempt_count", "billing_reason", "collection_method",
    # github objects
    "repository", "issue", "pull_request", "commits", "head_commit", "sender", "hook", "hook_id", "zen",
    "installation", "organization", "label", "labels", "milestone", "merged", "draft", "distinct", "forced",
    "created", "deleted", "compare", "timestamp", "added", "removed", "modified", "events", "active", "config",
    "content_type", "insecure_ssl",
}
FREE_TEXT_KEYS = {"description", "title", "body", "message", "statement_descriptor", "reason", "failure_message",
                  "name", "comment", "note"}


def _hidden(value: str) -> str:
    digest = hashlib.sha256(value.encode()).hexdigest()[:6]
    return f"[hidden: {len(value)} chars, #{digest}]"


def redact_value(key: str | None, value):
    if isinstance(value, dict):
        return {k: redact_value(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(key, v) for v in value]
    if not isinstance(value, str):
        return value  # numbers, booleans, null
    if key is not None and is_sensitive_name(key):
        return "[REDACTED]"
    if key in SHOWN_KEYS or key in FREE_TEXT_KEYS:
        return mask(value)
    return _hidden(value)


def redact_body(text: str, indent: int | None = None) -> str:
    """Redact a stored body for display or for the model. JSON field by field; other text by the regex masker."""
    try:
        payload = json.loads(text)
    except ValueError:
        return mask(text)
    return json.dumps(redact_value(None, payload), indent=indent, ensure_ascii=False)
