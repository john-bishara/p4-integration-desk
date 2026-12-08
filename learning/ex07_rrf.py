"""Exercise 7: Reciprocal Rank Fusion.

Fuse several ranked id lists: score(id) = sum over lists of 1 / (k + rank), rank starting at 1.
Return (id, score) sorted by score descending, ties broken by lower id.
"""


def rrf_fuse(rankings: list[list[int]], k: int = 60) -> list[tuple[int, float]]:
    """rrf_fuse([[1, 2, 3], [3, 1]]) -> [(1, 1/61 + 1/62), (3, 1/63 + 1/61), (2, 1/62)] order 1, 3, 2."""
    raise NotImplementedError
