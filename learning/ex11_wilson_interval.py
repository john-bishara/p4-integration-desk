"""Exercise 11: the Wilson score interval for a proportion.

With n cases and k successes, p = k / n and z = 1.96 (95%):
  centre = (p + z^2 / (2n)) / (1 + z^2 / n)
  half   = z * sqrt(p(1 - p) / n + z^2 / (4n^2)) / (1 + z^2 / n)
Return (centre - half, centre + half), rounded to 3 places; (0.0, 0.0) when n == 0.
Unlike p +/- z*sqrt(p(1-p)/n), it never leaves [0, 1] and is not zero-width at p = 0 or 1.
"""


def wilson_interval(successes: int, n: int, z: float = 1.96) -> tuple[float, float]:
    """wilson_interval(3, 3) -> (0.438, 1.0); wilson_interval(0, 10) -> (0.0, 0.278)."""
    raise NotImplementedError
