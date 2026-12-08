import pytest

from learning.ex14_cost_cap import call_cost, may_call


def test_call_cost() -> None:
    assert call_cost({"input_tokens": 1_000_000, "output_tokens": 0}) == pytest.approx(2.0)
    usage = {"input_tokens": 2000, "output_tokens": 500, "cache_creation_input_tokens": None, "cache_read_input_tokens": 1000}
    assert call_cost(usage) == pytest.approx(0.004 + 0.005 + 0.0001)


def test_may_call() -> None:
    assert may_call(0.0, 0.04, 3.50)
    assert may_call(3.46, 0.04, 3.50)
    assert not may_call(3.47, 0.04, 3.50)
