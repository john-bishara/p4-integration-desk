"""Exercise 16: split benchmark cases by source group, so held-out never shares a source with dev.

`group_split(groups, dev_share, seed)` shuffles the sorted, de-duplicated group names with random.Random(seed),
puts the first round(len * dev_share) of them in "dev" and the rest in "heldout", and returns {group: split}.
`leaked_groups(cases)` returns the sorted group names that appear in both splits (cases are dicts with "source"
and "split"); a correct split returns [].
Why: p4-semisynth-v1 splits by source unit (GitHub event type, Stripe resource, REST tag, text template). If one
event type were in both splits, a prompt tuned on dev would have already seen held-out payloads, and the held-out
score would overstate how the model does on new material. Try it on backend/benchmarks/semisynth/frozen/cases.jsonl.
"""

import random
from typing import Any


def group_split(groups: list[str], dev_share: float, seed: int) -> dict[str, str]:
    """group_split(["a", "b", "a"], 0.5, 1) -> {"a": ..., "b": ...}: one dev, one heldout"""
    raise NotImplementedError


def leaked_groups(cases: list[dict[str, Any]]) -> list[str]:
    """leaked_groups([{"source": "x", "split": "dev"}, {"source": "x", "split": "heldout"}]) -> ["x"]"""
    raise NotImplementedError
