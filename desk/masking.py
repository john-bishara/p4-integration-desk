"""Mask secrets and personal data before any text goes to the model or the screen.

Order matters: specific token formats first, then generic patterns.
"""
import re

_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"\b(?:sk|pk|rk)_(?:test|live)_[A-Za-z0-9]{6,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bwhsec_[A-Za-z0-9_]{6,}"), "[REDACTED_WEBHOOK_SECRET]"),
    (re.compile(r"\bsk-ant-[A-Za-z0-9_\-]{6,}"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})"), "[REDACTED_TOKEN]"),
    (re.compile(r"(?i)\b(bearer|token)\s+[A-Za-z0-9._\-~+/=]{6,}"), r"\1 [REDACTED_TOKEN]"),
    (re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"), "[EMAIL]"),
    (re.compile(r'("last4"\s*:\s*")\d{4}(")'), r"\1[CARD_LAST4]\2"),
    # card fragments in free text: "ending in 4242", "last4 4242", "**** 4242"
    (re.compile(r"(?i)\b(ending in|ends in|ends with|last ?4|last four(?: digits)?)(\s*:?\s*)\d{4}\b"),
     r"\1\2[CARD_LAST4]"),
    (re.compile(r"(?:[*•xX]{2,}[ \-]?)+\d{4}\b"), "[CARD_LAST4]"),
    # generic credentials: "token: abc", "api_key=...", "password = ...", "secret: ..."
    (re.compile(r"(?i)\b(token|api[_\-]?key|access[_\-]?key|password|passwd|secret)(\"?\s*[:=]\s*\"?)"
                r"(?!\[REDACTED)[^\s\"',;]{4,}"), r"\1\2[REDACTED]"),
]
_CARD = re.compile(r"\b(?:\d[ \-]?){12,18}\d\b")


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


def mask(text: str) -> str:
    if not text:
        return text
    for pattern, replacement in _PATTERNS:
        text = pattern.sub(replacement, text)
    return _CARD.sub(_mask_card, text)
