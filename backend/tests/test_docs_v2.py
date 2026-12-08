"""Honesty checks for the v2 README draft (V2-RULES "Honesty"; ruling R4).

Only the block between the v2-measured markers is checked against the results JSON: v1 figures quoted for
comparison sit outside it. Every percentage inside the block must equal, at one decimal place, a rate in the
latest results file's `metrics` (rows are excluded, so a case-level number cannot pass by accident).
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
README_V2 = REPO_ROOT / "docs" / "v2" / "README-v2.md"
CV_ENTRY = REPO_ROOT / "docs" / "CV-ENTRY.md"
RESULTS_DIR = REPO_ROOT / "backend" / "benchmarks" / "results"
START, END = "<!-- v2-measured:start -->", "<!-- v2-measured:end -->"
PARITY = "v1 parity via replay (no new paid run)"
REPLAY_ROW = re.compile(r"claude_v1_replay(?!\.json)")  # the results file name is not a figure
PCT = re.compile(r"(\d+(?:\.\d+)?)\s*%")


CITED = re.compile(r"`backend/benchmarks/results/([^`/]+\.json)`")


def _latest_results() -> dict[str, Any]:
    """The results file the README's measured section names; else the newest by name (names start with the
    run date). Several results files can exist (e.g. a separate paid claude_v2 run), so naming wins."""
    cited = CITED.findall(_readme())
    if cited:
        path = RESULTS_DIR / cited[0]
        assert path.is_file(), f"README cites a results file that does not exist: {cited[0]}"
    else:
        files = [f for f in sorted(RESULTS_DIR.glob("*.json")) if not _superseded(f)]
        assert files, "no benchmark results JSON"
        path = files[-1]
    assert not _superseded(path), f"{path.name} is marked superseded and must not be cited"
    assert _complete(path), f"{path.name} has complete: false (aborted or mid-run) and must not be cited"
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def _superseded(path: Path) -> bool:
    return bool(json.loads(path.read_text(encoding="utf-8")).get("superseded"))


def _complete(path: Path) -> bool:
    """Files without the key (v1-style offline runs) are complete; a paid run writes complete: false until done."""
    return json.loads(path.read_text(encoding="utf-8")).get("complete", True) is True


def test_superseded_results_are_never_a_source() -> None:
    run1 = RESULTS_DIR / "2026-12-08-claude_v2-run1.json"
    assert _superseded(run1)  # shared-workspace leak (DESIGN §16)
    assert run1.name not in _readme()
    assert not _superseded(RESULTS_DIR / CITED.findall(_readme())[0])


def _rates(node: Any, out: set[float]) -> set[float]:
    if isinstance(node, bool) or node is None:
        return out
    if isinstance(node, (int, float)):
        if 0 <= node <= 1:
            out.add(round(node * 100, 1))
    elif isinstance(node, dict):
        for value in node.values():
            _rates(value, out)
    elif isinstance(node, list):
        for value in node:
            _rates(value, out)
    return out


def _measured_block(text: str) -> str:
    assert text.count(START) == 1 and text.count(END) == 1, "exactly one v2-measured block"
    block = text.split(START, 1)[1].split(END, 1)[0]
    assert block.strip()
    return block


def _readme() -> str:
    return README_V2.read_text(encoding="utf-8")


def test_readme_v2_no_ex_microsoft() -> None:
    for path in (README_V2, CV_ENTRY):
        assert "ex-microsoft" not in path.read_text(encoding="utf-8").lower(), path


def test_readme_v2_labels_synthetic_benchmark() -> None:
    text = _readme()
    assert "synthetic" in text
    assert "The benchmark is synthetic: 130 cases written for this project" in text


def test_every_measured_percentage_is_in_results_json() -> None:
    allowed = _rates(_latest_results()["metrics"], set())
    found = [float(m) for m in PCT.findall(_measured_block(_readme()))]
    assert found, "the measured block quotes no percentages"
    missing = sorted({v for v in found if round(v, 1) not in allowed})
    assert not missing, f"percentages not in the results JSON metrics: {missing}"


def test_replay_figures_carry_parity_label() -> None:
    for path in (README_V2, CV_ENTRY):
        for line in path.read_text(encoding="utf-8").splitlines():
            if "91.8%" in line or REPLAY_ROW.search(line):
                assert PARITY in line, f"{path.name}: {line!r}"


CLAUDE_START, CLAUDE_END = "<!-- v2-claude-measured:start -->", "<!-- v2-claude-measured:end -->"
CLAUDE_RESULTS = "2026-12-08-claude_v2-3runs.json"


def test_claude_v2_block_matches_its_own_results_file() -> None:
    """The live claude_v2 figures sit in their own block, checked against the file the section cites."""
    text = _readme()
    assert text.count(CLAUDE_START) == 1 and text.count(CLAUDE_END) == 1, "exactly one v2-claude-measured block"
    section = text.split("### Claude v2", 1)[1].split(CLAUDE_START, 1)[0]
    assert f"`backend/benchmarks/results/{CLAUDE_RESULTS}`" in section
    path = RESULTS_DIR / CLAUDE_RESULTS
    assert not _superseded(path) and _complete(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    allowed = _rates(data["metrics"], set())
    block = text.split(CLAUDE_START, 1)[1].split(CLAUDE_END, 1)[0]
    found = [float(m) for m in PCT.findall(block)]
    assert found, "the claude_v2 block quotes no percentages"
    missing = sorted({v for v in found if round(v, 1) not in allowed})
    assert not missing, f"percentages not in {CLAUDE_RESULTS} metrics: {missing}"
    assert "reported as measured" in text  # the poor result is stated, not hidden


def test_incomplete_results_are_never_a_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A results file the README cites must be a finished run: `complete: false` (aborted or mid-run) is refused."""
    cited = RESULTS_DIR / CITED.findall(_readme())[0]
    assert json.loads(cited.read_text(encoding="utf-8")).get("complete", True) is True

    fake_dir = tmp_path / "results"
    fake_dir.mkdir()
    (fake_dir / "partial.json").write_text(json.dumps({"complete": False, "metrics": {}}), encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "RESULTS_DIR", fake_dir)
    monkeypatch.setattr(sys.modules[__name__], "_readme", lambda: "`backend/benchmarks/results/partial.json`")
    with pytest.raises(AssertionError, match="complete"):
        _latest_results()


FAIR_START, FAIR_END = "<!-- v2-claude-fair-measured:start -->", "<!-- v2-claude-fair-measured:end -->"
FAIR_RESULTS = "2026-12-08-claude_v2-mirror2-3runs.json"


def test_claude_v2_fair_block_matches_its_own_results_file() -> None:
    text = _readme()
    assert text.count(FAIR_START) == 1 and text.count(FAIR_END) == 1
    section = text.split("### Claude v2 with fair evidence", 1)[1].split(FAIR_START, 1)[0]
    assert f"`backend/benchmarks/results/{FAIR_RESULTS}`" in section
    path = RESULTS_DIR / FAIR_RESULTS
    assert not _superseded(path) and _complete(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data.get("mirror") == "v2"
    allowed = _rates(data["metrics"], set())
    block = text.split(FAIR_START, 1)[1].split(FAIR_END, 1)[0]
    found = [float(m) for m in PCT.findall(block)]
    assert found
    missing = sorted({v for v in found if round(v, 1) not in allowed})
    assert not missing, f"percentages not in {FAIR_RESULTS} metrics: {missing}"
    assert "Post hoc" in text and "reported as measured" in text  # both results, with the caveat


SS_FREE_START, SS_FREE_END = "<!-- v2-semisynth-free-measured:start -->", "<!-- v2-semisynth-free-measured:end -->"
SS_FREE_RESULTS = "2026-12-08-semisynth-free.json"
SS_CLAUDE_START = "<!-- v2-semisynth-claude-measured:start -->"
SS_CLAUDE_END = "<!-- v2-semisynth-claude-measured:end -->"
SS_CLAUDE_RESULTS = "2026-12-08-semisynth-claude_v2-3runs.json"
SS_HEADING = "### Semi-synthetic benchmark p4-semisynth-v1"


def _block(text: str, start: str, end: str) -> str:
    assert text.count(start) == 1 and text.count(end) == 1, start
    return text.split(start, 1)[1].split(end, 1)[0]


def _check_block(block: str, data: dict[str, Any], name: str) -> None:
    allowed = _rates(data["metrics"], set())
    found = [float(m) for m in PCT.findall(block)]
    assert found, f"the {name} block quotes no percentages"
    missing = sorted({v for v in found if round(v, 1) not in allowed})
    assert not missing, f"percentages not in {name} metrics: {missing}"


def test_semisynth_blocks_match_their_results_files() -> None:
    text = _readme()
    section = text.split(SS_HEADING, 1)[1].split("### Gateway ack latency", 1)[0]
    assert "semi-synthetic" in section
    for start, end, name in ((SS_FREE_START, SS_FREE_END, SS_FREE_RESULTS),
                             (SS_CLAUDE_START, SS_CLAUDE_END, SS_CLAUDE_RESULTS)):  # fmt: skip
        assert f"`backend/benchmarks/results/{name}`" in section
        path = RESULTS_DIR / name
        assert not _superseded(path)
        data = json.loads(path.read_text(encoding="utf-8"))
        assert data.get("dataset_name") == "p4-semisynth-v1"
        _check_block(_block(text, start, end), data, name)


def test_semisynth_claude_partial_run_is_disclosed() -> None:
    """The claude file stopped early (outage, then the per-run cap). It may be cited only with run 3 marked partial,
    the outage errors stated, and runs 1-2 quoted from their own per-run metrics."""
    data = json.loads((RESULTS_DIR / SS_CLAUDE_RESULTS).read_text(encoding="utf-8"))
    assert data["complete"] is False and data["aborted_at_cap"] is True and data["mirror"] == "v2"
    block = _block(_readme(), SS_CLAUDE_START, SS_CLAUDE_END)
    assert "partial" in block and "outage errors scored wrong" in block
    for split in ("heldout", "all"):
        runs = data["metrics"]["claude_v2"][split]["runs"]
        assert len(runs) == 3 and runs[0]["errors"] == runs[1]["errors"] == 0 and runs[2]["errors"] > 0
        for run in runs[:2]:
            assert f"{round(run['accuracy'] * 100, 1)}%" in block
        assert runs[2]["cases"] < runs[0]["cases"]


SS_RERUN_START = "<!-- v2-semisynth-rerun-measured:start -->"
SS_RERUN_END = "<!-- v2-semisynth-rerun-measured:end -->"
SS_RERUN_RESULTS = "2026-12-08-semisynth-claude_v2-run3-rerun.json"


def test_semisynth_rerun_block_matches_a_complete_identical_run() -> None:
    """The clean run-3 rerun is cited only if it finished and used the same cases, prompt and mirror."""
    text = _readme()
    assert f"`backend/benchmarks/results/{SS_RERUN_RESULTS}`" in text
    rerun = json.loads((RESULTS_DIR / SS_RERUN_RESULTS).read_text(encoding="utf-8"))
    first = json.loads((RESULTS_DIR / SS_CLAUDE_RESULTS).read_text(encoding="utf-8"))
    assert (
        rerun["complete"] is True
        and rerun["aborted_at_cap"] is False
        and not _superseded(RESULTS_DIR / SS_RERUN_RESULTS)
    )
    for key in ("cases_sha256", "payloads_sha256", "prompt_sha256", "mirror", "dataset_name"):
        assert rerun[key] == first[key], key
    assert rerun["cost"]["model"] == first["cost"]["model"] and rerun["cost"]["effort"] == first["cost"]["effort"]
    assert rerun["metrics"]["claude_v2"]["heldout"]["runs"][0]["errors"] == 0
    _check_block(_block(text, SS_RERUN_START, SS_RERUN_END), rerun, SS_RERUN_RESULTS)
    assert SS_CLAUDE_START in text  # the partial run stays on record


SS2_FREE = ("<!-- v2-semisynth2-free-measured:start -->", "<!-- v2-semisynth2-free-measured:end -->",
            "2026-12-08-semisynth2-free.json")  # fmt: skip
SS2_CLAUDE = ("<!-- v2-semisynth2-claude-measured:start -->", "<!-- v2-semisynth2-claude-measured:end -->",
              "2026-12-08-semisynth2-claude_v2-3runs.json")  # fmt: skip


def test_semisynth2_blocks_match_complete_fresh_runs() -> None:
    """The calibrated-gate result is cited only from complete runs on p4-semisynth-v2 with the gate it claims."""
    text = _readme()
    section = text.split("### Calibrated gate on a fresh held-out set", 1)[1].split("### Gateway ack latency", 1)[0]
    assert "Post hoc" in section and "semi-synthetic" in section
    for start, end, name in (SS2_FREE, SS2_CLAUDE):
        assert f"`backend/benchmarks/results/{name}`" in section
        data = json.loads((RESULTS_DIR / name).read_text(encoding="utf-8"))
        assert data.get("dataset_name") == "p4-semisynth-v2" and data.get("complete", True) is True
        assert data["dataset"]["dev"] == 0  # a pure held-out set
        _check_block(_block(text, start, end), data, name)
    claude = json.loads((RESULTS_DIR / SS2_CLAUDE[2]).read_text(encoding="utf-8"))
    assert claude["llm_confidence_threshold"] == 0.7 and claude["confidence_threshold"] == 0.8
    assert claude["mirror"] == "v2" and claude["cost"]["failed_attempts"] == 0
