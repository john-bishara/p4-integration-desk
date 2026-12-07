import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("rel", ["evals/cases.jsonl", "evals/split.json"])
def test_benchmark_cases_frozen(rel: str) -> None:
    tagged = subprocess.run(["git", "show", f"v1.0:{rel}"], cwd=REPO_ROOT, capture_output=True, check=True).stdout
    current = (REPO_ROOT / rel).read_bytes()
    assert tagged.replace(b"\r\n", b"\n") == current.replace(b"\r\n", b"\n")
