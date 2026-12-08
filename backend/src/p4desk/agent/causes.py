"""The frozen root-cause list (copied from v1 `CAUSE_NAMES`; v2 adds none) and verdict normalisation."""

import re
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


# ---- L-13: evidence must quote what the model was shown; draft replies are checked before approval ----

_FACT_TOKEN = re.compile(r"[a-z0-9][a-z0-9_.:/\-]*[a-z0-9]|[a-z0-9]")
_SPECIFIC_CHARS = frozenset("0123456789_-./:")
MIN_QUOTED_VALUE_CHARS = 6
MIN_QUOTED_PHRASE_CHARS = 8
MAX_SCALAR_CHARS = 40


def _leaves(value: Any, key: str = "") -> list[tuple[str, Any]]:
    if isinstance(value, dict):
        out: list[tuple[str, Any]] = []
        for k, v in value.items():
            out.extend(_leaves(v, str(k)))
        return out
    if isinstance(value, list):
        return [leaf for item in value for leaf in _leaves(item, key)]
    return [(key, value)]


def _render(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if value is None:
        return "null"
    return str(value)


def _tokens(text: str) -> set[str]:
    return set(_FACT_TOKEN.findall(text.lower()))


def evidence_is_quoted(fact: str, sources: Any) -> bool:
    """True when `fact` quotes a value present in `sources` (the facts and diagnostics the model was given):
    - a specific token of the fact (one with a digit or one of `_ - . / :`, e.g. `429`, `signature_mismatch`,
      `2026-11-30`) is a token of some value; or
    - some string value of at least MIN_QUOTED_VALUE_CHARS characters, or two consecutive words of one (at least
      MIN_QUOTED_PHRASE_CHARS characters together, e.g. "bad credentials"), appears in the fact; or
    - the fact names a field (`signature_valid`, or with spaces) together with that field's short scalar value.
    A heuristic grounding check: it shows the fact cites something the model saw, not that the claim is true."""
    low = fact.lower()
    fact_tokens = _tokens(low)
    specific = {t for t in fact_tokens if any(c in _SPECIFIC_CHARS for c in t)}
    value_tokens: set[str] = set()
    for key, value in _leaves(sources):
        rendered = _render(value)
        r_low = rendered.lower()
        value_tokens |= _tokens(r_low)
        if isinstance(value, str) and len(rendered.strip()) >= MIN_QUOTED_VALUE_CHARS:
            if r_low.strip() in low:
                return True
            words = r_low.split()
            for i in range(len(words) - 1):  # a quoted part: two consecutive words of the value
                phrase = f"{words[i]} {words[i + 1]}"
                if len(phrase) >= MIN_QUOTED_PHRASE_CHARS and phrase in low:
                    return True
        k = key.lower()
        if (
            len(k) >= 4
            and not isinstance(value, dict | list)
            and len(r_low) <= MAX_SCALAR_CHARS
            and (k in low or k.replace("_", " ") in low)
            and r_low in fact_tokens | {low}
        ):
            return True
    return bool(specific & value_tokens)


def verify_evidence(verdict: dict[str, Any], sources: Any) -> dict[str, Any]:
    """For model-written verdicts (L-13): drop evidence that quotes nothing the model was shown, and when any was
    dropped lower the confidence to low (the gate then escalates) and say so in the note. It runs after
    `ground_evidence` and never changes the cause: an unverified answer is escalated with its cause, so the
    predicted cause (what the benchmark scores) is the model's own."""
    evidence = list(verdict.get("evidence") or [])
    kept = [e for e in evidence if evidence_is_quoted(str(e.get("fact") or ""), sources)]
    dropped = len(evidence) - len(kept)
    if not dropped:
        return verdict
    note = (
        f"{dropped} evidence item(s) quoted no value from the delivery facts or diagnostics and were dropped; "
        f"confidence lowered to low. {verdict.get('escalation_note') or ''}"
    ).strip()
    return {**verdict, "evidence": kept, "confidence": "low", "escalation_note": note}


MAX_REPLY_CHARS = 2000
DEFAULT_REPLY_URL_DOMAINS = ("stripe.com", "github.com", "githubstatus.com")
# A URL with a scheme, a www. host, or a bare host under a common TLD. Bare dotted names such as an event type
# ("invoice.paid") are not URLs.
_URL = re.compile(
    r"(?i)\b(?:(?:https?|ftp)://(?P<h1>[^\s/?#<>\"'()\[\]]+)"
    r"|(?P<h2>www\.[a-z0-9.\-]+)"
    r"|(?P<h3>(?:[a-z0-9\-]+\.)+(?:com|net|org|io|dev|app|co|ai|me|info|biz|xyz|site|online|link|ly|example|test"
    r"|ru|cn|tk|top|click|shop|live|page|cloud|us|uk|de|eu))\b)"
)


def reply_urls(reply: str) -> list[str]:
    hosts = []
    for m in _URL.finditer(reply):
        host = (m.group("h1") or m.group("h2") or m.group("h3") or "").lower()
        host = host.rsplit("@", 1)[-1].split(":", 1)[0].rstrip(".")
        if host:
            hosts.append(host)
    return hosts


def _allowed_host(host: str, domains: tuple[str, ...]) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def check_reply(
    verdict: dict[str, Any], domains: tuple[str, ...] = DEFAULT_REPLY_URL_DOMAINS
) -> tuple[dict[str, Any], list[str]]:
    """(verdict, flags). A reply over MAX_REPLY_CHARS is cut to that length and flagged `reply_too_long`; each URL
    host outside `domains` (or their subdomains) is flagged `reply_url_not_allowlisted:<host>` and left in place
    (not stripped), so the reviewer sees exactly what was drafted. Any flag keeps the verdict out of approval."""
    reply = str(verdict.get("customer_reply") or "")
    flags: list[str] = []
    for host in dict.fromkeys(reply_urls(reply)):
        if not _allowed_host(host, domains):
            flags.append(f"reply_url_not_allowlisted:{host[:100]}")
    if len(reply) > MAX_REPLY_CHARS:
        flags.append("reply_too_long")
        verdict = {**verdict, "customer_reply": reply[:MAX_REPLY_CHARS]}
    return verdict, flags
