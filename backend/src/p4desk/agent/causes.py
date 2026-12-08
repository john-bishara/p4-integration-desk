"""The frozen root-cause list (copied from v1 `CAUSE_NAMES`; v2 adds none) and verdict normalisation."""

import ipaddress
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
# What counts as a link (branch review L-1):
# - a URL with any scheme, or none (`//host`), or `http:/host`: its host (a name, an IPv4 or a bracketed IPv6
#   address), after any `user@`; a backslash ends the host, since browsers read it as `/`; a single-label host
#   (`php://input`, `localhost`) is not a public link;
# - a bare host name under ANY top-level label (`evil.zip`, `stripe-billing.help/login`, the domain of an e-mail);
# - a bare IPv4 or IPv6 address, checked with `ipaddress` (so a time such as `12:30:45` is not one);
# - the defanged forms (`evil[.]com`, `evil(dot)com`, `hxxp://`), undone before matching.
# The only dotted names let through end in a word that is NOT a top-level domain, so nobody can register a name
# under it: a provider event action (`invoice.paid`, `checkout.session.completed`), a code file extension
# (`StripeController.php`) or a payload field (`data.object.amount`, `issue.title`). Each word was checked against
# the IANA root zone list (version 2026120800); `java`, `total`, `data`, `id`, `name` and `email` ARE top-level
# domains and so stay links.
_DEFANGED = (
    (re.compile(r"(?i)[\[({]\s*(?:\.|dot)\s*[\])}]"), "."),
    (re.compile(r"(?i)\bhxxp"), "http"),
    (re.compile(r"\[:\]"), ":"),
)
_SCHEME_URL = re.compile(
    r"(?i)(?:\b[a-z][a-z0-9+.\-]*:)?//(?P<host>\[[0-9a-f:.]+\]|[^\s/?#<>\"'()\[\]\\]+)"  # any scheme, or none (`//x`)
    r"|\bhttps?:[/\\](?P<host2>[^\s/?#<>\"'()\[\]\\]+)"  # `http:/evil.com`, which browsers repair
)
_BARE_HOST = re.compile(
    r"(?i)(?<![\w.\-/])"
    r"(?P<host>(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z][a-z0-9\-]{0,61}[a-z0-9])"
    r"(?![\w\-]|\.[a-z0-9])"
)
_BARE_IPV4 = re.compile(r"(?<![\w.])(?P<host>\d{1,3}(?:\.\d{1,3}){3})(?!\w|\.\d)")
_BARE_IPV6 = re.compile(r"(?i)(?<![\w:.])\[?(?P<host>[0-9a-f]{0,4}(?::[0-9a-f]{0,4}){2,7})\]?(?![\w:])")
EVENT_ACTIONS = frozenset(
    "paid failed created updated deleted succeeded completed opened closed canceled cancelled expired finalized "
    "voided refunded captured attached detached reopened merged edited labeled unlabeled assigned unassigned "
    "submitted dismissed requested published released pending processing approved rejected reversed synchronize "
    "resolved transferred renewed activated deactivated uncollectible overdue upcoming".split()
)
NOT_TOP_LEVEL_DOMAINS = EVENT_ACTIONS | frozenset(
    # code file extensions
    "php js json yaml yml html htm xml txt log csv jsx tsx ts css scss toml ini cfg conf env sql lock rb "
    # payload field names
    "amount currency title number object status type message body customer metadata state action login ref sha "
    "version headers signature secret key".split()
)


def _undefang(text: str) -> str:
    for pattern, repl in _DEFANGED:
        text = pattern.sub(repl, text)
    return text


def _ip(candidate: str) -> str | None:
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def _url_host(raw: str) -> str:
    host = raw.lower().rsplit("@", 1)[-1]
    if host.startswith("["):
        return host[1 : host.find("]")] if "]" in host else host[1:]
    return host.split(":", 1)[0].rstrip(".")


def reply_urls(reply: str) -> list[str]:
    """Every link host in the reply, in order found (see the note above); IP addresses in canonical form."""
    text = _undefang(reply)
    hosts: list[str] = []
    for m in _SCHEME_URL.finditer(text):
        host = _url_host(m.group("host") or m.group("host2") or "")
        ip = _ip(host)
        if ip or "." in host:  # a single label (`php://input`, `localhost`) leads nowhere public
            hosts.append(ip or host)
    rest = _SCHEME_URL.sub(" ", text)  # a scheme URL's host is counted once, above
    for m in _BARE_IPV4.finditer(rest):
        if ip := _ip(m.group("host")):
            hosts.append(ip)
    for m in _BARE_IPV6.finditer(rest):
        candidate = m.group("host")
        if ("::" in candidate or candidate.count(":") == 7) and (ip := _ip(candidate)):
            hosts.append(ip)
    for m in _BARE_HOST.finditer(rest):
        host = m.group("host").lower()
        if host.rsplit(".", 1)[-1] not in NOT_TOP_LEVEL_DOMAINS:
            hosts.append(host)
    return hosts


def _allowed_host(host: str, domains: tuple[str, ...]) -> bool:
    """The exact domain or a subdomain of it, on a label boundary (`notstripe.com` is not `stripe.com`)."""
    host = host.lower().rstrip(".")
    return any(host == d or host.endswith("." + d) for d in (x.lower().rstrip(".") for x in domains if x))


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
