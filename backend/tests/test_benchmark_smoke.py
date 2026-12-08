"""Smoke test of the v2 benchmark: 5 frozen cases, offline engine, fake embedder, test Postgres."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

REPO_ROOT = Path(__file__).resolve().parents[2]
LATEST = REPO_ROOT / "evals" / "results" / "latest.json"
METRIC_KEYS = {
    "cases",
    "accuracy",
    "accuracy_ci95",
    "auto_approve_rate",
    "auto_approved_precision",
    "escalation_rate",
    "rag_hit_at_3",
    "p50_latency_ms",
    "errors",
}


async def test_smoke_five_cases_offline(_migrated: str, db_session: AsyncSession, tmp_path: Path) -> None:
    from benchmarks import run_benchmark
    from benchmarks.v1_adapter import build_case, close_case
    from desk.diagnose.engines import run_engine  # v1, on sys.path via the adapter

    latest_mtime = LATEST.stat().st_mtime_ns
    out = tmp_path / "smoke.json"
    code = await run_benchmark.main_async(
        [
            "--engines", "offline", "--runs", "1", "--embedder", "fake", "--limit", "5",
            "--database-url", _migrated, "--out", str(out),
        ]
    )  # fmt: skip
    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))

    rows = report["rows"]
    assert len(rows) == 5
    for row in rows:
        assert {"case", "split", "lang", "category", "label", "predicted", "correct", "confidence", "route"} <= set(row)
        assert {"rag_hit_at_3", "latency_ms"} <= set(row)
        assert row["route"] in ("approve", "escalate")
        assert row["rag_hit_at_3"] is None if row["label"] == "needs_human" else row["rag_hit_at_3"] in (True, False)
    for split in ("all", "dev", "heldout"):
        m = report["metrics"]["offline"][split]
        assert METRIC_KEYS <= set(m)

    # parity: the v2 graph reports the same root cause as v1's offline engine run directly on the same case
    for case, row in zip(run_benchmark.load_cases()[:5], rows, strict=True):
        app, incident, case_text = await build_case(case)
        try:
            d = await run_engine("offline", incident, app, case_text=case_text, run=1)
        finally:
            close_case(app)
        assert row["case"] == case["id"]
        assert row["engine_predicted"] == d.root_cause
        assert row["predicted"] == d.root_cause, row

    assert LATEST.stat().st_mtime_ns == latest_mtime


def test_out_path_under_evals_results_is_refused(tmp_path: Path) -> None:
    from benchmarks import run_benchmark

    with pytest.raises(SystemExit):
        run_benchmark.parse_args(["--out", str(REPO_ROOT / "evals" / "results" / "x.json")])


def test_error_rows_never_count_as_correct() -> None:
    from benchmarks.run_benchmark import split_metrics

    rows = [
        {"label": "needs_human", "predicted": "needs_human", "correct": False, "error": "CassetteMissing: x",
         "route": "escalate", "rag_hit_at_3": None, "latency_ms": 1.0},
        {"label": "rate_limited", "predicted": "rate_limited", "correct": True, "error": None,
         "route": "approve", "rag_hit_at_3": True, "latency_ms": 3.0},
    ]  # fmt: skip
    m = split_metrics(rows)
    assert m["cases"] == 2
    assert m["errors"] == 1
    assert m["accuracy"] == 0.5
    assert m["auto_approve_rate"] == 0.5
    assert m["auto_approved_precision"] == 1.0
    assert m["rag_hit_at_3"] == 1.0


def test_precision_is_none_when_nothing_auto_approved() -> None:
    from benchmarks.run_benchmark import split_metrics

    rows = [{"label": "x", "predicted": "y", "correct": False, "error": None, "route": "escalate",
             "rag_hit_at_3": False, "latency_ms": 1.0}]  # fmt: skip
    assert split_metrics(rows)["auto_approved_precision"] is None
