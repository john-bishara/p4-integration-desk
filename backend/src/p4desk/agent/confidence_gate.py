"""Confidence gate (DESIGN §7): levels map to 0.4/0.7/0.9; below the threshold or needs_human → escalate."""

from typing import Any, Literal

CONFIDENCE_MAP: dict[str, float] = {"high": 0.9, "medium": 0.7, "low": 0.4}


def to_score(level: str) -> float:
    return CONFIDENCE_MAP.get(level, 0.0)


def gate(verdict: dict[str, Any], threshold: float) -> Literal["escalate", "approve"]:
    if verdict.get("root_cause") == "needs_human":
        return "escalate"
    return "approve" if to_score(str(verdict.get("confidence"))) >= threshold else "escalate"
