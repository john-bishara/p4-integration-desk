"""Exercise 17: report a benchmark run that broke part-way, without hiding or flattering it.

`per_run(rows)` takes result rows (dicts with "run", "correct" (bool) and "error" (str or None)) and returns
{run: {"cases": n, "correct": k, "errors": e, "accuracy": k / n}} with runs as ints, errored rows counted as wrong.
`complete_runs(summary, expected_cases)` returns the sorted run numbers that saw every case and had no errors.
Why: the semi-synthetic claude_v2 run lost its third run to a network outage (13 APIConnectionError rows) and then
hit its per-run cost cap. Averaging all rows as if they were one clean run would mix an infrastructure fault into
the model's accuracy; quietly dropping the errored rows would flatter it. Reporting each run, and naming which ones
are complete, keeps every row as measured. Note also that pooling runs 1 and 2 into one Wilson interval would be
wrong: they are the same 160 cases seen twice, not 320 independent cases.
Try it on backend/benchmarks/results/2026-12-08-semisynth-claude_v2-3runs.json ("rows").
"""

from typing import Any


def per_run(rows: list[dict[str, Any]]) -> dict[int, dict[str, Any]]:
    """per_run([{"run": 1, "correct": True, "error": None}]) -> {1: {"cases": 1, "correct": 1, "errors": 0, ...}}"""
    raise NotImplementedError


def complete_runs(summary: dict[int, dict[str, Any]], expected_cases: int) -> list[int]:
    """complete_runs({1: {"cases": 3, "errors": 0, ...}, 2: {"cases": 2, "errors": 1, ...}}, 3) -> [1]"""
    raise NotImplementedError
