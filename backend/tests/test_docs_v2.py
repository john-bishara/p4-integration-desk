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
