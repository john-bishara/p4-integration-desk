"""Exercise 15: split a classifier's errors into "abstained" and "named the wrong cause".

Rows are dicts with "label", "predicted" and "correct" (the benchmark results JSON uses these keys).
`error_split` returns (wrong_abstentions, wrong_named): wrong rows where predicted is "needs_human", and the rest.
`named_precision` is correct / total over rows whose prediction is NOT "needs_human" (0.0 if there are none).
Why: claude_v2 scored 47% on the synthetic benchmark, but 68 of its 69 errors were "needs_human" and it was right
43 of 44 times when it named a cause. One accuracy number hides whether a model is wrong or just cautious, and
those need different fixes (more evidence vs. a better model or prompt). Try it on
backend/benchmarks/results/2026-12-08-claude_v2-3runs.json, run 1.
"""

from typing import Any


def error_split(rows: list[dict[str, Any]]) -> tuple[int, int]:
    """error_split([{"predicted": "needs_human", "correct": False}, {"predicted": "rate_limited", "correct": False}]) -> (1, 1)"""
    raise NotImplementedError


def named_precision(rows: list[dict[str, Any]]) -> float:
    """named_precision([{"predicted": "rate_limited", "correct": True}, {"predicted": "needs_human", "correct": False}]) -> 1.0"""
    raise NotImplementedError
