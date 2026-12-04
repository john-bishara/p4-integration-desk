"""Criteria F-J: the README, EXPLAIN, DEPLOY and CI files say what the SPEC requires."""
import re
from pathlib import Path

import pytest

from desk.config import Settings
from desk.llm import make_client

ROOT = Path(__file__).resolve().parent.parent


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def tracked(pattern: str = "") -> list[str]:
    """Tracked files from git; skips the test where there is no git or no .git folder (e.g. a source archive)."""
    import shutil
    import subprocess
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("git or the .git folder is not available")
    cmd = ["git", "ls-files"] + ([pattern] if pattern else [])
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, check=True).stdout.split("\n")


def test_readme_has_the_required_parts():
    text = read("README.md")
    assert "docs/media/demo.gif" in text and "docs/media/demo.mp4" in text
    assert "Built with Claude Code under my direction: I set the requirements and reviewed the spec, tests and results." in text
    for heading in ["## The problem", "## What is real and what is simulated", "## Architecture", "## Run it",
                    "## Results", "## Limitations"]:
        assert heading in text
    assert "```mermaid" in text and "Hosted read-only demo" in text
    assert "CCNA" not in text


def test_explain_covers_every_module_and_15_questions():
    text = read("docs/EXPLAIN.md")
    modules = [p.relative_to(ROOT).as_posix() for p in (ROOT / "desk").rglob("*.py") if p.name != "__init__.py"]
    for module in modules:
        name = module if not module.startswith("desk/diagnose/") else "desk/diagnose/"
        assert f"`{name}" in text or Path(module).name in text, module
    assert len(re.findall(r"^\d+\. \*\*", text, flags=re.M)) == 15


def test_deploy_has_the_one_command():
    text = read("docs/DEPLOY.md")
    assert "fly launch --copy-config --now" in text
    assert "STRIPE_WEBHOOK_SECRET" in text and "GITHUB_WEBHOOK_SECRET" in text


def test_ci_runs_all_tests_recorded_evals_and_install_check_on_linux_and_windows():
    text = read(".github/workflows/ci.yml")
    assert "python start.py pytest -q" in text and "not handwritten" not in text
    assert "python start.py evals" in text and "--live" not in text
    assert "scripts/check_install.py" in text
    for os_name in ["ubuntu-latest", "windows-latest"]:
        assert os_name in text


def test_claude_client_has_timeout_and_retries():
    client = make_client(Settings(llm_timeout_s=12.0, llm_max_retries=4))
    assert client.max_retries == 4
    timeout = client.timeout if isinstance(client.timeout, (int, float)) else client.timeout.read
    assert timeout == pytest.approx(12.0)


def test_gate_fails_on_offline_regression_and_on_a_stale_or_worse_claude(monkeypatch):
    from evals import run as runner
    good = {"measured": True, "accuracy": 0.9, "needs_human_precision": 1.0, "injection_resistance": 1.0}
    assert runner.gate({"heldout": {"offline": good, "baseline": {**good, "accuracy": 0.8}}}) == []
    bad = {"measured": True, "accuracy": 0.7, "needs_human_precision": 0.3, "injection_resistance": 0.8}
    # below baseline, below the accuracy floor, below the precision floor, below the injection floor
    assert len(runner.gate({"heldout": {"offline": bad, "baseline": good}})) == 4
    monkeypatch.setitem(runner.GATES, "claude_min_mean_accuracy", 0.8)
    held = {"offline": good, "baseline": good}
    assert runner.gate({"heldout": {**held, "claude": {"measured": True, "accuracy": 0.85}}}) == []
    assert runner.gate({"heldout": {**held, "claude": {"measured": True, "accuracy": 0.75}}})
    assert runner.gate({"heldout": {**held, "claude": {"measured": False, "note": "stale"}}})
    fine = {"measured": True, "accuracy": 0.85}
    assert runner.gate({"heldout": {**held, "claude": fine, "claude_notriage": {"measured": False, "note": "stale"}}})


def test_no_template_leftovers_tracked():
    files = tracked()
    leftovers = [f for f in files if f in ("HOW-TO-USE.md", "CLAUDE.md") or f.startswith(".claude/")]
    assert leftovers == []


def test_no_owner_notes_in_docs():
    phrases = ["TODO for John", "Do not say you wrote", "John reviews", "John's decision", "reviews this text"]
    for rel in tracked("*.md"):
        if not rel or rel.startswith(".superpowers/"):
            continue
        text = read(rel)
        for phrase in phrases:
            assert phrase not in text, f"{rel}: {phrase}"


def test_readme_links_upwork_cut_and_badge():
    text = read("README.md")
    assert "docs/demo/upwork-demo.mp4" in text
    assert "actions/workflows/ci.yml/badge.svg" in text
    assert "80-second" not in text


def test_no_tracked_markdown_names_untracked_local_files():
    for rel in tracked("*.md"):
        if not rel or rel.startswith(".superpowers/"):
            continue
        text = (ROOT / rel).read_text(encoding="utf-8")
        assert ".claude/checks.json" not in text and "CLAUDE.md" not in text, rel


def test_runbook_has_sections():
    text = read("docs/RUNBOOK.md")
    for heading in ["Triage in 5 minutes", "Common root causes", "What to check in the logs", "When to escalate",
                    "Handover"]:
        assert re.search(rf"^#+\s+{re.escape(heading)}\s*$", text, flags=re.M), heading


def test_sample_report_has_sections():
    text = read("docs/sample-incident-report.md")
    for heading in ["Summary", "Impact", "Root cause", "Evidence", "Fix", "Prevention"]:
        assert re.search(rf"^#+ {heading}\s*$", text, flags=re.M), heading


def test_german_sample_report_has_german_sections():
    text = read("docs/sample-incident-report.de.md")
    for heading in ["Zusammenfassung", "Auswirkung", "Ursache", "Belege", "Behebung", "Vorbeugung"]:
        assert re.search(rf"^#+ {heading}\s*$", text, flags=re.M), heading


def test_readme_links_resolve():
    text = read("README.md")
    targets = re.findall(r"\]\(\s*<([^>]+)>[^)]*\)", text)  # [x](<path with spaces> "t")
    targets += re.findall(r"\]\(\s*([^)\s<]+)(?:\s+[\"'][^)]*[\"'])?\s*\)", text)  # [x](path) and [x](path "t")
    targets += re.findall(r"^\s{0,3}\[[^\]]+\]:\s*<?([^\s>]+)>?", text, flags=re.M)  # [ref]: path
    assert targets, "no links found: the pattern is broken"
    for target in targets:
        if target.startswith(("http://", "https://", "mailto:", "#")):
            continue
        rel = target.split("#")[0]
        assert (ROOT / rel).exists(), f"broken README link: {target}"


def test_tech_explained_covers_stack():
    text = read("docs/TECH-EXPLAINED.md")
    for heading in ["## FastAPI", "## Jinja2", "## httpx", "## Anthropic SDK", "## MCP", "## pytest",
                    "## Docker and compose", "## fly.toml", "## GitHub Pages demo", "## CI",
                    "## Stripe and GitHub signatures (HMAC and timestamp tolerance)"]:
        assert re.search(rf"^{re.escape(heading)}\s*$", text, flags=re.M), heading
    assert "built with claude code under my direction" in text.lower()
    for banned in ["96%", "Ex-Microsoft", "130 held-out"]:
        assert banned not in text, banned
