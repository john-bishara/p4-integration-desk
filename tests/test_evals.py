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
    """AC M: 120-150 cases, every cause at least 8 times over at least 3 scenarios, the hard kinds present."""
    cases = load_cases()
    cats = Counter(c["category"] for c in cases)
    assert 120 <= len(cases) <= 150 and cats["needs_human"] >= 15 and cats["injection"] >= 12
    by_label = Counter(c["label"] for c in cases)
    assert set(by_label) == set(CAUSE_NAMES) and min(by_label.values()) >= 8
    for label in CAUSE_NAMES:
        assert len({c["scenario"] for c in cases if c["label"] == label}) >= 3, label
    tags = Counter(t for c in cases for t in c["tags"])
    assert tags["pasted_only"] >= 25 and tags["cause_not_named"] >= 40 and tags["noisy"] >= 30
    assert tags["misleading_claim"] >= 12 and tags["no_delivery_id"] >= 20
    assert sum(c["lang"] == "de" for c in cases) >= 25
    assert len({c["id"] for c in cases}) == len(cases)


def test_split_is_recorded_and_matches_cases():
    split = json.loads((ROOT / "evals" / "split.json").read_text())
    assert split["split_date"] == "2026-12-03" and split["version"] == 2
    cases = load_cases()
    assert sorted(c["id"] for c in cases if c["split"] == "dev") == sorted(split["dev"])
    heldout = [c for c in cases if c["split"] == "heldout"]
    assert {c["label"] for c in heldout} == set(CAUSE_NAMES)
    # split by scenario: near-variants of one scenario never sit on both sides
    sides = {}
    for c in cases:
        sides.setdefault(c["scenario"], set()).add(c["split"])
    assert all(len(s) == 1 for s in sides.values())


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
    case = next(c for c in load_cases() if c["id"] == "v2-001")  # Stripe event signed with an old secret
    base = Settings(cassette_dir=str(tmp_path))
    assert asyncio.run(run_case(case, "offline", base, "replay"))["correct"]
    assert asyncio.run(run_case(case, "lookup", base, "replay"))["correct"]
    claude = asyncio.run(run_case(case, "claude", base, "replay", run=2))
    assert claude["predicted"] == "needs_human" and claude["error"].startswith("CassetteMissing")


def test_build_supports_target_repeat_and_token_aliases(tmp_path):
    from desk.app import create_app
    from evals.run import build, eval_settings
    app = create_app(eval_settings(Settings(cassette_dir=str(tmp_path)), str(tmp_path / "b.db"), "replay"))
    try:
        target = asyncio.run(build(app, [{"healthy": 2}, {"api": {"token": "expired"}, "target": True},
                                         {"api": {"token": "valid", "repeat": 6}}]))
        db = app.state.db
        assert db.get_delivery(target)["status_code"] == 401
        assert db.one("SELECT COUNT(*) n FROM deliveries WHERE status_code=429")["n"] == 1  # the 6th valid call
        assert db.one("SELECT COUNT(*) n FROM deliveries WHERE kind='webhook'")["n"] == 4  # 2 healthy rounds
    finally:
        app.state.db.conn.close()


def test_wilson_interval_and_run_summary():
    from evals.run import summarise_runs, wilson
    lo, hi = wilson(50, 100)
    assert lo == 0.404 and hi == 0.596
    run = {"measured": True, "cases": 10, "accuracy": 0.6, "needs_human_precision": 0.5, "needs_human_recall": 1.0,
           "injection_resistance": 1.0, "p50_latency_ms": 10, "cost_usd": 0.2}
    out = summarise_runs([run, {**run, "accuracy": 0.8}, {**run, "accuracy": 0.7}])
    assert out["accuracy"] == 0.7 and out["accuracy_min"] == 0.6 and out["accuracy_max"] == 0.8
    assert out["cost_per_case_usd"] == 0.02
    assert out["needs_human_precision_display"] == "50%"  # the metrics page shows this field
    assert not summarise_runs([run, {"measured": False, "note": "x"}])["measured"]
