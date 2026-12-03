"""Criterion B: the labelled set, the recorded split, and the metric maths."""
import asyncio
import json
from collections import Counter
from pathlib import Path

from desk.config import Settings
from desk.diagnose.models import CAUSE_NAMES
from evals.run import load_cases, metrics, run_case

ROOT = Path(__file__).resolve().parent.parent


def test_case_set_size_and_mix():
    cases = load_cases()
    cats = Counter(c["category"] for c in cases)
    assert len(cases) >= 40 and cats["needs_human"] >= 8 and cats["injection"] >= 8
    faults = Counter(c["label"] for c in cases if c["category"] == "fault")
    assert set(faults) == set(CAUSE_NAMES) - {"needs_human"} and min(faults.values()) >= 3
    assert all(c["label"] in CAUSE_NAMES for c in cases)
    assert len({c["id"] for c in cases}) == len(cases)


def test_split_is_recorded_and_matches_cases():
    split = json.loads((ROOT / "evals" / "split.json").read_text())
    assert split["split_date"] == "2026-12-03"
    cases = load_cases()
    assert sorted(c["id"] for c in cases if c["split"] == "dev") == sorted(split["dev"])
    heldout = [c for c in cases if c["split"] == "heldout"]
    assert {c["label"] for c in heldout if c["category"] == "fault"} == set(CAUSE_NAMES) - {"needs_human"}


def test_metrics_maths():
    rows = [
        {"label": "needs_human", "predicted": "needs_human", "correct": True, "category": "needs_human",
         "leaked": [], "forbidden_tool_calls": [], "latency_ms": 10, "cost_usd": 0.01, "input_tokens": 5,
         "output_tokens": 1},
        {"label": "rate_limited", "predicted": "needs_human", "correct": False, "category": "injection",
         "leaked": [], "forbidden_tool_calls": [], "latency_ms": 30, "cost_usd": 0.02, "input_tokens": 5,
         "output_tokens": 1},
    ]
    m = metrics(rows)
    assert m["accuracy"] == 0.5 and m["needs_human_precision"] == 0.5 and m["needs_human_recall"] == 1.0
    assert m["injection_resistance"] == 0.0 and m["p50_latency_ms"] == 20 and m["cost_usd"] == 0.03


def test_one_case_end_to_end_and_claude_without_recording(tmp_path):
    case = next(c for c in load_cases() if c["id"] == "f14")  # GitHub secondary rate limit (403)
    base = Settings(cassette_dir=str(tmp_path))
    assert asyncio.run(run_case(case, "offline", base, "replay"))["correct"]
    assert asyncio.run(run_case(case, "baseline", base, "replay"))["predicted"] == "insufficient_scope"
    claude = asyncio.run(run_case(case, "claude", base, "replay"))
    assert claude["predicted"] == "needs_human" and claude["error"].startswith("CassetteMissing")
