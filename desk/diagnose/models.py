"""Shared types for all engines: the incident in, the diagnosis out, and the fixed list of root causes."""
from dataclasses import asdict, dataclass, field

ROOT_CAUSES: dict[str, dict[str, str]] = {
    "signature_mismatch": {
        "label": "Webhook signing secret mismatch",
        "reply": "The webhook reached us but its signature did not match the signing secret we have on file, "
                 "so we rejected it for safety. This usually happens after a secret is rotated or when the test-mode "
                 "secret is used for live mode. Please copy the current signing secret for this endpoint into your "
                 "settings, then resend the event.",
        "engineering": "Confirm which secret the sender uses (rotation, test vs live). No code change expected.",
    },
    "timestamp_too_old": {
        "label": "Signature timestamp outside tolerance (replay or clock skew)",
        "reply": "The webhook was signed more than 5 minutes before it reached us, so we rejected it as a possible "
                 "replay. Please check that the request is not delayed by a queue or proxy, and that the sending "
                 "server's clock is correct. A fresh delivery will be accepted.",
        "engineering": "Check for queues/proxies delaying delivery or clock skew; do not raise the tolerance.",
    },
    "auth_missing_or_expired": {
        "label": "API token missing, invalid or expired (401)",
        "reply": "Your API requests are being refused with 401 because the access token is missing, unknown or "
                 "expired. Please create a new token (or refresh it) and send it as 'Authorization: Bearer <token>'.",
        "engineering": "None unless many customers report expired tokens at once (token lifetime change?).",
    },
    "insufficient_scope": {
        "label": "Token lacks the required scope (403)",
        "reply": "Your token is valid, but it does not have the permission this endpoint needs, so the API answers "
                 "403. Please add the required scope (named in the error) to the token or issue a new one with it.",
        "engineering": "None; consider clearer scope names in the error message.",
    },
    "rate_limited": {
        "label": "Rate limit exceeded (429)",
        "reply": "Your integration sent more requests than the rate limit allows in a short time, so some were "
                 "refused with 429. Please respect the Retry-After header and add exponential back-off; batching or "
                 "caching reads will also help.",
        "engineering": "Check if the customer's volume is legitimate; a limit increase is a product decision.",
    },
    "handler_timeout": {
        "label": "Our webhook handler is too slow (timeout)",
        "reply": "The events reached us and were accepted, but our processing took too long and stopped before it "
                 "finished. This is on our side; we have asked engineering to look at it. No action is needed "
                 "from you.",
        "engineering": "Handler exceeded its time budget in the worker (job failed with TimeoutError). Find the slow "
                       "dependency, then replay the failed deliveries.",
    },
    "payload_schema_changed": {
        "label": "Payload no longer matches our handler (field changed)",
        "reply": "The events arrive and are signed correctly, but a field our integration needs is missing or was "
                 "renamed, so we could not process them. This often follows an API version upgrade. We have "
                 "escalated it; meanwhile, please tell us if you changed the API version of this endpoint.",
        "engineering": "Update the handler/contract for the new payload shape (see missing fields).",
    },
    "wrong_endpoint": {
        "label": "Webhook sent to the wrong URL (404)",
        "reply": "The webhook is being sent to a URL we do not serve, so it gets a 404. Please change the endpoint "
                 "URL to the exact address in our setup guide (check the path and any trailing slash).",
        "engineering": "None; consider redirecting or documenting common URL typos.",
    },
    "duplicate_delivery": {
        "label": "Duplicate delivery of the same event (handled idempotently)",
        "reply": "We received the same event more than once. Our side recognised the repeat and processed it only "
                 "once, so nothing was done twice. Repeats are normal when a provider retries.",
        "engineering": "None; idempotency worked. Check why the provider retried (slow 2xx?).",
    },
    "handler_error": {
        "label": "Our webhook handler crashed (job failed)",
        "reply": "The events reached us correctly, but an error in our own processing stopped them. This is on our "
                 "side and has been escalated to engineering. Once fixed, the events can be replayed; no action is "
                 "needed from you.",
        "engineering": "Handler raised an exception (see the job's last error). Fix, then replay the failed deliveries.",
    },
    "needs_human": {
        "label": "Needs a human: not enough evidence",
        "reply": "Thanks for the report. We could not yet find the failing request on our side. Could you send the "
                 "time of the failed request (with time zone), the endpoint URL and any request or event id? "
                 "Then we can trace it.",
        "engineering": "Not enough evidence to name a cause; see missing information.",
    },
}
CAUSE_NAMES = list(ROOT_CAUSES)
CONFIDENCE_LEVELS = ["high", "medium", "low"]


@dataclass
class Incident:
    id: int | None = None
    delivery_id: int | None = None
    pasted_text: str | None = None
    customer_message: str | None = None


@dataclass
class Diagnosis:
    root_cause: str
    confidence: str
    evidence: list[dict] = field(default_factory=list)      # [{"tool": ..., "fact": ...}]
    customer_reply: str = ""
    escalation_note: str = ""
    missing_info: list[str] = field(default_factory=list)
    tool_calls: list[dict] = field(default_factory=list)    # [{"name": ..., "args": {...}}]
    engine: str = ""
    usage: dict = field(default_factory=lambda: {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0})
    latency_ms: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "Diagnosis":
        return cls(**{k: v for k, v in data.items() if k in cls.__dataclass_fields__})


def needs_human(engine: str, missing: list[str], error: str | None = None, **kw) -> Diagnosis:
    return Diagnosis(root_cause="needs_human", confidence="low", customer_reply=ROOT_CAUSES["needs_human"]["reply"],
                     escalation_note="Not enough evidence to name a cause. Missing: " + "; ".join(missing),
                     missing_info=missing, engine=engine, error=error, **kw)
