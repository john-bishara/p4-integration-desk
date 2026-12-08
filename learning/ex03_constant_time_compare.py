"""Exercise 03: constant-time signature comparison.

Implement `safe_equal` so that comparing two hex signatures does not leak,
through timing, how many leading characters matched. Use the stdlib, not `==`.
"""


def safe_equal(expected: str, received: str) -> bool:
    """Return True iff the two strings are equal, in constant time."""
    raise NotImplementedError
