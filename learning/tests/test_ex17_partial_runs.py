from learning.ex17_partial_runs import complete_runs, per_run


def test_per_run_counts_errors_as_wrong() -> None:
    rows = [
        {"run": 1, "correct": True, "error": None},
        {"run": 1, "correct": False, "error": None},
        {"run": 2, "correct": True, "error": None},
        {"run": 2, "correct": False, "error": "api_error:APIConnectionError"},
    ]
    s = per_run(rows)
    assert s[1] == {"cases": 2, "correct": 1, "errors": 0, "accuracy": 0.5}
    assert s[2] == {"cases": 2, "correct": 1, "errors": 1, "accuracy": 0.5}


def test_complete_runs_needs_every_case_and_no_errors() -> None:
    summary = {
        1: {"cases": 3, "correct": 3, "errors": 0, "accuracy": 1.0},
        2: {"cases": 3, "correct": 2, "errors": 1, "accuracy": 2 / 3},
        3: {"cases": 2, "correct": 2, "errors": 0, "accuracy": 1.0},
    }
    assert complete_runs(summary, 3) == [1]
