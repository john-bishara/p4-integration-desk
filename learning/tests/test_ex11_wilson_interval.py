from learning.ex11_wilson_interval import wilson_interval


def test_wilson_interval() -> None:
    assert wilson_interval(0, 0) == (0.0, 0.0)
    assert wilson_interval(3, 3) == (0.438, 1.0)
    assert wilson_interval(0, 10) == (0.0, 0.278)
    lo, hi = wilson_interval(50, 100)
    assert lo < 0.5 < hi and round(lo + hi, 3) == 1.0
