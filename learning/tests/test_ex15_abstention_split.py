import pytest

from learning.ex15_abstention_split import error_split, named_precision

ROWS = [
    {"label": "rate_limited", "predicted": "needs_human", "correct": False},
    {"label": "handler_error", "predicted": "needs_human", "correct": False},
    {"label": "needs_human", "predicted": "needs_human", "correct": True},
    {"label": "wrong_endpoint", "predicted": "wrong_endpoint", "correct": True},
    {"label": "rate_limited", "predicted": "handler_timeout", "correct": False},
]


def test_error_split() -> None:
    assert error_split(ROWS) == (2, 1)
    assert error_split([]) == (0, 0)


def test_named_precision() -> None:
    assert named_precision(ROWS) == pytest.approx(0.5)
    assert named_precision([r for r in ROWS if r["predicted"] == "needs_human"]) == 0.0
