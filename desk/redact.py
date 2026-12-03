"""Allowlist redaction for webhook bodies: show what we know is safe, hide everything else by default.

The regex masker (masking.py) is a blocklist: it only hides formats it knows. That is fine for free text, but a
new secret format in a new field would slip through. So payloads are redacted field by field:
- SHOWN_KEYS: ids, types, states, amounts and other structural fields. Shown (strings still pass the masker).
- FREE_TEXT_KEYS: human-written text (descriptions, titles, messages). Shown through the masker, because it is
  often the evidence (and where prompt injections hide).
- URLs (url, *_url, compare): scheme, host and path shape only; userinfo, query and long path segments hidden.
- `name`: shown under a repository, label or organization; anywhere else it is likely a person, so hidden.
- Everything under `metadata` (merchant-defined, anything can be in there) is hidden, numbers included.
- Every other string value: replaced by "[hidden: N chars, #abc123]". The short hash (an HMAC with a key made
  at start-up) lets you see that two values are equal without seeing either. Numbers, booleans and nulls are
  kept; key names are always kept, so a renamed field (amount -> amount_cents) is still visible.
- A key whose name says secret (password, token, cvc, ...) is "[REDACTED]" whatever its value's type.
Bodies that are not JSON fall back to the regex masker.
"""
import hashlib
import hmac
import json
import re
import secrets
from urllib.parse import urlsplit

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
                  "comment", "note"}
# `name` is a repository or label name under these parents, but a person's name anywhere else (billing details)
NAME_PARENTS = {"repository", "organization", "label", "labels", "milestone", "hook", "installation"}
HIDE_ALL_UNDER = {"metadata"}  # merchant-defined key/values: anything can be in there, so every value is hidden
# A URL path segment is shown only if it looks like a route word ("hooks", "payment_intents"), a short id ("v1",
# "T0") or a number ("42"). Anything longer that mixes letters and digits is likely a token (Slack webhook
# secrets, reset links, signed URLs), whatever its length, so it is hidden.
_PATH_SEGMENT_OK = re.compile(r"^(?:[A-Za-z._~-]{0,16}|[A-Za-z0-9_-]{1,7}|[0-9]{1,12})$")
_HASH_KEY = secrets.token_bytes(16)  # per process: the short hash shows equality within a view, and cannot be
                                     # brute-forced back to a short value (a phone number) offline


def _hidden(value) -> str:
    text = str(value)
    digest = hmac.new(_HASH_KEY, text.encode(), hashlib.sha256).hexdigest()[:6]
    return f"[hidden: {len(text)} chars, #{digest}]"


def safe_url(value: str) -> str:
    """Scheme, host and the shape of the path. Userinfo, query strings, fragments and long segments are hidden."""
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        if ":" in host:  # IPv6 needs its brackets back, or the port is ambiguous
            host = f"[{host}]"
    except ValueError:
        return _hidden(value)
    if not parts.scheme or not host:
        return _hidden(value)
    segments = [seg if _PATH_SEGMENT_OK.match(seg) else "[hidden]"
                for seg in parts.path.split("/")]
    url = f"{parts.scheme}://{host}{port}{'/'.join(segments)}"
    return url + ("?[hidden query]" if parts.query else "")


def _is_url_key(key: str | None) -> bool:
    return key is not None and (key == "url" or key.endswith("_url") or key == "compare")


def redact_value(key: str | None, value, parent: str | None = None, hide_all: bool = False):
    if key is not None and is_sensitive_name(key):
        return "[REDACTED]"  # whatever the type: a numeric card code or a nested credentials object
    hide_all = hide_all or key in HIDE_ALL_UNDER
    if isinstance(value, dict):  # under metadata even key names are free text: an email can be a key
        return {(mask(k) if hide_all else k): redact_value(k, v, key, hide_all) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_value(key, v, parent, hide_all) for v in value]
    if value is None or isinstance(value, bool):
        return value
    if hide_all:
        return _hidden(value)
    if not isinstance(value, str):
        return value  # numbers: amounts, counts, timestamps
    if _is_url_key(key):
        return safe_url(value)
    if key == "name" and parent in NAME_PARENTS:
        return mask(value)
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
