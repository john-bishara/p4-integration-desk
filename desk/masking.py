"""Mask secrets and personal data before any text goes to the model or the screen.

Order matters: specific token formats first, then generic patterns.
"""
import base64
import binascii
import re

_CRED_KEY = r"(?:(?<![A-Za-z0-9_\-])|(?<=\\[nrt]))((?:[A-Za-z0-9]{1,30}[_\-]){0,4}(?:token|api[_\-]?key|access[_\-]?key|password|passwd|pass|secret|cookie|session[_\-]?id|sid|(?:php)?sessid|jsessionid))"

_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(?:sk|pk|rk)_(?:test|live)_[A-Za-z0-9]{6,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bwhsec_[A-Za-z0-9_]{6,}"), "[REDACTED_WEBHOOK_SECRET]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{6,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"), "[REDACTED_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}"), "[REDACTED_TOKEN]"),
    # "Bearer <token>", "token <token>", "Basic <base64>" (but not challenges like Bearer realm="x")
    # A value only counts as a token if it has a digit or is long, so "token expired" stays readable.
    (re.compile(r"(?i)\b(bearer|token|basic)\s+(?![A-Za-z_]+=\\?\")"
                r"(?=[A-Za-z0-9._\-~+/=]*\d|[A-Za-z0-9._\-~+/=]{16,})[A-Za-z0-9._\-~+/=]{6,}"), r"\1 [REDACTED_TOKEN]"),
    (re.compile(r"(?i)\b(bearer)(\"?\s*[:=]\s*\"?)[A-Za-z0-9._\-~+/=]{6,}"), r"\1\2[REDACTED_TOKEN]"),
    # starts only at a word boundary and caps the local part, so long runs of letters stay linear
    (re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,}"), "[EMAIL]"),
    (re.compile(r'(?i)("last[_\-]?4"\s*:\s*")\d{4}(")'), r"\1[CARD_LAST4]\2"),
    # card fragments in free text: "ending in 4242", "ending 4242", "last 4 digits: 4242", "**** 4242"
    (re.compile(r"(?i)\b(ending(?: in)?|ends(?: in| with)?|last[ _\-]?4(?: digits)?|last four(?: digits)?)([ \t]{0,3}[:=]?[ \t]{0,3})"
                r"(?!(?:19|20)\d\d\b)\d{4}\b"), r"\1\2[CARD_LAST4]"),  # "period ending 2024" is a year
    # written so it cannot backtrack exponentially on long runs of "*" or "x"
    # (possessive quantifiers and a start-of-chain lookbehind keep it linear; needs Python 3.11+)
    # at least 3 mask characters, so codes like "xx-1234" stay readable
    (re.compile(r"(?<![*•xX])(?<![*•xX]{2}[ \-])[*•xX]{3,}+(?:[ \-][*•xX]{2,}+)*+[ \-]?\d{4}\b"), "[CARD_LAST4]"),
    # generic credentials, also with a prefix: "client_secret": "...", access_token=..., password: ...
    # A key may also follow a literal \n, \r or \t (a multi-line log stored as JSON text).
    # A quoted value runs to the same quote that opened it; escape sequences (é, \\) are part of the value.
    # every pair on a raw "Cookie:" header line (only at the start of a line, so prose and JSON stay readable)
    (re.compile(r"(?im)^([ \t]*(?:set-)?cookie[ \t]*:[ \t]*)[^\n]+"), r"\1[REDACTED]"),
    # the same after a literal \n in JSON-stored text; the value stops at the next \r, \n or closing quote
    (re.compile(r"(?i)(?<=\\n)([ \t]*(?:set-)?cookie[ \t]*:[ \t]*)(?:[^\n\\\"]|\\(?![rn\"]))+"), r"\1[REDACTED]"),
    # plain quotes: "password": "ab\"cd" (an escaped quote is part of the value)
    (re.compile(_CRED_KEY + r"([\"']?\s*[:=]\s*)([\"'])(?:[^\"'\\\n]|\\[^\n]|(?!\3)[\"'])+(\3)", re.I),
     r"\1\2\3[REDACTED]\4"),
    # escaped quotes, as in JSON stored inside a JSON string: {\"password\": \"...\"} or a log line password: \"...\"
    (re.compile(_CRED_KEY + r"(\\?[\"']?\s*[:=]\s*)(\\([\"']))(?:[^\"'\\\n]|\\\\\\[\"']|\\(?!\4)[^\n]|(?!\4)[\"'])+(\\\4)", re.I),
     r"\1\2\3[REDACTED]\5"),
    (re.compile(_CRED_KEY + r"(\\?[\"']?\s*[:=]\s*)(?!\\?[\"'\[])(?:[^\s\"',;\\]|\\[^\s\"'])(?:[^\s\"',;\\]|\\[^\s\"']){3,}+",
                re.I), r"\1\2[REDACTED]"),
]
# Field and header names are split into words (snake, kebab and camelCase), so "author" or "keyboard"
# stay visible while "x-api-key", "accessToken" and "client_secret" are redacted.
_NAME_WORD = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
_SENSITIVE_WORDS = {"key", "apikey", "token", "secret", "password", "passwd", "pass", "auth", "authorization",
                    "cookie", "session", "sessionid", "sid", "credential", "credentials", "oauth", "cvc", "cvv"}
# run-together names: "clientsecret", "accesstoken", "jsessionid"
_SENSITIVE_ENDINGS = ("token", "secret", "password", "passwd", "apikey", "accesskey", "secretkey", "privatekey",
                      "sessionid", "sessid", "cookie")


def is_sensitive_name(name: str) -> bool:
    words = [w.lower() for w in _NAME_WORD.findall(str(name))]
    if words[-2:] == ["idempotency", "key"]:  # a retry id, not a credential; support needs to see it
        return False
    if words[-2:] == ["page", "token"] or (words and words[-1].endswith("pagetoken")):
        return False  # pagination cursors are evidence, not secrets
    words = [w for w in words if w != "authenticated"]  # a login flag; other words in the name still count
    words = [w.rstrip("0123456789") for w in words]  # "token2"
    words += [w[:-1] for w in words if len(w) > 3 and w.endswith("s")]  # also "secrets" -> "secret"
    return any(w in _SENSITIVE_WORDS or w.endswith(_SENSITIVE_ENDINGS)
               or (w.startswith("auth") and not w.startswith("author")) for w in words)


_CARD = re.compile(r"(?<![+\d])\b(?:\d[ \-]?){12,18}\d\b")


def _luhn_ok(digits: str) -> bool:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        n = int(ch)
        if i % 2 == 1:
            n = n * 2 - 9 if n * 2 > 9 else n * 2
        total += n
    return total % 10 == 0


def _mask_card(match: re.Match) -> str:
    digits = re.sub(r"\D", "", match.group(0))
    return "[CARD]" if 13 <= len(digits) <= 19 and _luhn_ok(digits) else match.group(0)


_BASIC = re.compile(r"(?i)\b(basic)\s+([A-Za-z0-9+/]{4,}={0,2})(?![A-Za-z0-9+/=])")


def _mask_basic(match: re.Match) -> str:
    """'Basic <b64>' is a credential when it decodes to 'user:password'; plain words stay readable."""
    try:
        decoded = base64.b64decode(match.group(2), validate=True).decode("utf-8")
    except (binascii.Error, ValueError):
        return match.group(0)
    return f"{match.group(1)} [REDACTED_TOKEN]" if ":" in decoded else match.group(0)


def mask(text: str) -> str:
    if not text:
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    text = _BASIC.sub(_mask_basic, text)
    return _CARD.sub(_mask_card, text)


def mask_cut(text: str, limit: int) -> str:
    """Mask the whole text, then cut, so a secret across the cut is never half shown.
    (Masking only a prefix is not enough: a long token shrinking to [REDACTED_TOKEN] pulls unmasked text in.)
    Inputs are already capped upstream (1 MB bodies, form limits) and masking is linear."""
    return mask(text)[:limit]
