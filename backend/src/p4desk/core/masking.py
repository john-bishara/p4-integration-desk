"""Minimal secret/PII masking for any payload text that enters graph state, prompts, events or logs.

A small own-words subset of v1's masking (v2 imports nothing from `desk`): bearer/basic tokens, provider
key formats (sk_/pk_/rk_, whsec_, gh*_ / github_pat_, sk-ant-), JWTs, emails, 13-19 digit card numbers and
`password=` / `secret: ...`-style values.
"""

import re

_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\b(?:sk|pk|rk)_(?:test|live)_[A-Za-z0-9]{6,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bwhsec_[A-Za-z0-9_]{6,}"), "[REDACTED_WEBHOOK_SECRET]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{6,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"), "[REDACTED_TOKEN]"),
    (re.compile(r"\beyJ[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}\.[A-Za-z0-9_\-]{5,}"), "[REDACTED_TOKEN]"),
    # "Bearer <token>": only a value with a digit or 16+ chars counts, so "token expired" stays readable
    (
        re.compile(
            r"(?i)\b(bearer|token|basic)\s+(?=[A-Za-z0-9._\-~+/=]*\d|[A-Za-z0-9._\-~+/=]{16,})[A-Za-z0-9._\-~+/=]{6,}"
        ),
        r"\1 [REDACTED_TOKEN]",
    ),
    (re.compile(r"(?<![A-Za-z0-9._%+\-])[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,253}\.[A-Za-z]{2,}"), "[EMAIL]"),
    # 13-19 digits, optionally grouped by single spaces or dashes
    (re.compile(r"(?<!\d)\d(?:[ \-]?\d){12,18}(?!\d)"), "[CARD_NUMBER]"),
    (
        re.compile(
            r"(?i)\b((?:[a-z0-9]+[_\-])?(?:password|passwd|secret|api[_\-]?key|access[_\-]?token)\"?\s*[:=]\s*\"?)"
            r"[^\s\"',;&]+"
        ),
        r"\1[REDACTED]",
    ),
]


def mask_secrets(text: str) -> str:
    for pattern, repl in _PATTERNS:
        text = pattern.sub(repl, text)
    return text


def untrusted(text: str) -> str:
    """Masked, with '<' neutralised so data cannot close an <untrusted_data> wrapper."""
    return mask_secrets(text).replace("<", "\\u003c")


# ---- header names (L-7) ----
# Header names are split into words, so "author" stays visible while "x-api-key", "proxy-authorization",
# "x-auth-token" and "set-cookie" are redacted at storage time. Own words, same idea as v1's is_sensitive_name.
_NAME_WORD = re.compile(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])")
_SENSITIVE_WORDS = frozenset(
    {"key", "apikey", "token", "secret", "password", "passwd", "pass", "auth", "authorization", "cookie", "session",
     "sessionid", "sid", "credential", "credentials", "cvc", "cvv", "signature", "jwt", "bearer"}
)  # fmt: skip
_SENSITIVE_ENDINGS = ("token", "secret", "password", "passwd", "apikey", "accesskey", "secretkey", "privatekey",
                      "sessionid", "sessid", "cookie")  # fmt: skip
# Diagnostic headers whose names contain a sensitive word but whose values are evidence, not credentials: the
# provider inspector's allow-listed OAuth scope headers (an insufficient_scope diagnosis needs them).
KEEP_HEADER_NAMES = frozenset({"x-oauth-scopes", "x-accepted-oauth-scopes"})


def is_sensitive_header_name(name: str) -> bool:
    low = str(name).strip().lower()
    if low in KEEP_HEADER_NAMES:
        return False
    words = [w.lower() for w in _NAME_WORD.findall(str(name))]
    if words[-2:] == ["idempotency", "key"]:  # a retry id, not a credential
        return False
    words = [w.rstrip("0123456789") for w in words]
    words += [w[:-1] for w in words if len(w) > 3 and w.endswith("s")]
    return any(
        w in _SENSITIVE_WORDS or w.endswith(_SENSITIVE_ENDINGS) or (w.startswith("auth") and not w.startswith("author"))
        for w in words
    )
