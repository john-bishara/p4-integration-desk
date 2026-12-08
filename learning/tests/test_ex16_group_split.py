from learning.ex16_group_split import group_split, leaked_groups


def test_group_split_is_seeded_and_disjoint() -> None:
    groups = ["push", "issues", "ping", "issues", "release", "star"]
    a = group_split(groups, 0.4, 7)
    assert a == group_split(list(reversed(groups)), 0.4, 7)  # order of input does not matter
    assert set(a) == {"push", "issues", "ping", "release", "star"}
    assert sorted(a.values()).count("dev") == 2  # round(5 * 0.4)
    cases = [{"source": g, "split": a[g]} for g in groups]
    assert leaked_groups(cases) == []


def test_leaked_groups() -> None:
    cases = [
        {"source": "x", "split": "dev"},
        {"source": "x", "split": "heldout"},
        {"source": "y", "split": "dev"},
        {"source": "a", "split": "heldout"},
        {"source": "a", "split": "dev"},
    ]
    assert leaked_groups(cases) == ["a", "x"]
