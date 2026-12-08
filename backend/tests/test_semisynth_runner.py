"""`run_benchmark --dataset semisynth`: same runner and results format; the v1 default is unchanged."""

from __future__ import annotations

import json
from pathlib import Path

import pytest


def test_default_dataset_is_v1_and_load_cases_needs_no_argument() -> None:
    from benchmarks import run_benchmark

    assert run_benchmark.parse_args([]).dataset == "v1"
    cases = run_benchmark.load_cases()
    assert len(cases) == 130 and cases[0]["id"].startswith("v2-")


def test_semisynth_refuses_v1_replay() -> None:
    from benchmarks import run_benchmark

    with pytest.raises(SystemExit):
        run_benchmark.parse_args(["--dataset", "semisynth", "--engines", "claude_v1_replay"])


def test_dataset_info_hashes_the_cases_file_text() -> None:
    from benchmarks import run_benchmark
    from benchmarks.semisynth.builder import CASES_FILE, text_sha256

    info = run_benchmark.dataset_info("semisynth")
    assert info["dataset_name"] == "p4-semisynth-v1"
    assert info["cases_sha256"] == text_sha256(CASES_FILE)
    assert info["cases_file"] == "backend/benchmarks/semisynth/frozen/cases.jsonl"
    assert run_benchmark.dataset_info("v1")["cases_file"] == "evals/cases.jsonl"


def test_text_sha256_ignores_line_endings(tmp_path: Path) -> None:
    from benchmarks.semisynth.builder import text_sha256

    (tmp_path / "a").write_bytes(b"x\ny\n")
    (tmp_path / "b").write_bytes(b"x\r\ny\r\n")
    assert text_sha256(tmp_path / "a") == text_sha256(tmp_path / "b")


async def test_smoke_semisynth_offline(_migrated: str, tmp_path: Path) -> None:
    from benchmarks import run_benchmark

    out = tmp_path / "ss.json"
    code = await run_benchmark.main_async(
        [
            "--dataset", "semisynth", "--engines", "offline,lookup", "--runs", "1", "--embedder", "fake",
            "--limit", "4", "--database-url", _migrated, "--out", str(out),
        ]
    )  # fmt: skip
    assert code == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["dataset_name"] == "p4-semisynth-v1"
    assert len(report["cases_sha256"]) == 64
    assert len(report["rows"]) == 8
    cases = run_benchmark.load_cases("semisynth")[:4]
    for row in report["rows"]:
        case = next(c for c in cases if c["id"] == row["case"])
        assert row["label"] == case["label"] and row["recipe"] == case["recipe"]
        assert row["framing"] == case["framing"] and row["error"] is None
