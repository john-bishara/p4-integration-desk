"""The frozen root-cause list (copied from v1 `CAUSE_NAMES`; v2 adds none) and verdict normalisation."""

from typing import Any

CAUSE_NAMES: list[str] = [
    "signature_mismatch",
    "timestamp_too_old",
    "auth_missing_or_expired",
    "insufficient_scope",
    "rate_limited",
    "handler_timeout",
    "payload_schema_changed",
    "wrong_endpoint",
    "duplicate_delivery",
    "handler_error",
    "needs_human",
]
CONFIDENCE_LEVELS: list[str] = ["high", "medium", "low"]
EVIDENCE_SOURCES: list[str] = ["delivery", "provider_inspector", "net_probe"]

# Short default customer replies, used when a classifier supplies none (own words, no promises).
DEFAULT_REPLIES: dict[str, str] = {
    "signature_mismatch": "The webhook signature did not match the signing secret on file, so it was rejected. "
    "Please copy the current signing secret for this endpoint into your settings and resend the event.",
    "timestamp_too_old": "The webhook was signed too long before it reached us and was rejected as a possible "
    "replay. Please check for delays between the sender and us and that the sender's clock is correct.",
    "auth_missing_or_expired": "The request was not authorised: the credentials are missing or have expired. "
    "Please reconnect the integration or refresh its token.",
    "insufficient_scope": "The token is valid but lacks a permission this call needs. Please grant the missing "
    "scope and reconnect.",
    "rate_limited": "The provider is limiting how fast requests are sent. Please wait for the Retry-After "
    "interval before retrying and spread requests out.",
    "handler_timeout": "Your endpoint took too long to answer, so the delivery timed out. Please acknowledge "
    "quickly and do slow work in the background.",
    "payload_schema_changed": "The event's shape differs from what the handler expects. Please check the "
    "API version the endpoint is pinned to.",
    "wrong_endpoint": "The delivery went to an address that does not accept it. Please check the endpoint URL.",
    "duplicate_delivery": "The same event arrived more than once; this is normal for webhooks. Please make the "
    "handler idempotent on the event id.",
    "handler_error": "The event arrived but the handler failed while processing it. We are looking into it.",
    "needs_human": "We need an engineer to look at this one. We will get back to you.",
}


def ground_evidence(verdict: dict[str, Any], diagnostics: dict[str, Any]) -> dict[str, Any]:
    """Ruling R16: keep only evidence from "delivery" or a diagnostics tool that ran without a tool_error.

    A verdict naming a cause with no grounded evidence left becomes needs_human/low.
    """
    sources = {"delivery"} | {
        k for k, v in diagnostics.items() if k != "errors" and isinstance(v, dict) and v.get("error") != "tool_error"
    }
    kept = [e for e in verdict.get("evidence") or [] if e.get("tool") in sources]
    out = {**verdict, "evidence": kept}
    if verdict.get("root_cause") != "needs_human" and not kept:
        note = f"no grounded evidence for {verdict.get('root_cause')}. {verdict.get('escalation_note') or ''}".strip()
        out.update(
            root_cause="needs_human",
            confidence="low",
            escalation_note=note,
            customer_reply=DEFAULT_REPLIES["needs_human"],
        )
    return out


def normalise_verdict(raw: dict[str, Any]) -> dict[str, Any]:
    """Coerce any classifier output into the verdict shape. Never invents a cause: unknown → needs_human."""
    cause = raw.get("root_cause")
    level = raw.get("confidence")
    note = str(raw.get("escalation_note") or "")
    if cause not in CAUSE_NAMES:
        note = f"classifier returned an unknown cause {str(cause)[:40]!r}. {note}".strip()
        cause, level = "needs_human", "low"
    evidence = []
    for item in raw.get("evidence") or []:
        if isinstance(item, dict) and item.get("fact"):
            evidence.append({"tool": str(item.get("tool") or "unknown")[:60], "fact": str(item["fact"])[:400]})
    reply = raw.get("customer_reply")
    return {
        "root_cause": cause,
        "confidence": level if isinstance(level, str) else "unknown",
        "evidence": evidence,
        "customer_reply": reply if isinstance(reply, str) and reply.strip() else DEFAULT_REPLIES[str(cause)],
        "escalation_note": note,
    }
