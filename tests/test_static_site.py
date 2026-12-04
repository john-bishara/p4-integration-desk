"""The static GitHub Pages "Try it" site: same engine in the browser, honest figures, no outside requests."""
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import build_site  # noqa: E402

SAMPLE_INPUTS = {
    "secret": "Stripe 400 No signatures found matching the expected signature. key sk_live_abcdef1234567890 ops@example.com",
    "ssrf": "Please fetch http://169.254.169.254/latest/meta-data -> 404 not found",
    "empty": "   ",
    "too_long": "x" * 20_001,
    "html": "<script>alert(1)</script> 401 invalid_token",
}


@pytest.fixture(scope="module")
def site(tmp_path_factory):
    out = tmp_path_factory.mktemp("site") / "_site"
    build_site.main(out)
    return out


def inputs() -> dict:
    cases = [json.loads(line) for line in (ROOT / "evals" / "cases.jsonl").read_text(encoding="utf-8").splitlines()
             if line.strip()]
    found = {c["id"]: (c["incident"].get("pasted_text") or c["incident"].get("customer_message") or "") for c in cases}
    assert len(found) == 130
    return {**found, **SAMPLE_INPUTS}


def cpython_reference(path: Path) -> dict:
    run = subprocess.run([sys.executable, str(ROOT / "site" / "browser_engine.py"), str(path), str(ROOT)],
                         capture_output=True, text=True, encoding="utf-8", check=True, timeout=300)
    return json.loads(run.stdout)


def test_engine_files_are_shipped_unchanged(site):
    with zipfile.ZipFile(site / "engine.zip") as z:
        for rel in build_site.engine_paths():
            assert z.read(rel) == (ROOT / rel).read_bytes(), rel
        assert "desk/diagnose/offline.py" in z.namelist() and "desk/tools.py" in z.namelist()


def test_browser_and_server_share_the_paste_cap():
    sys.path.insert(0, str(ROOT / "site"))
    import browser_engine
    from desk import tryit
    assert browser_engine.MAX_PASTE_CHARS == tryit.MAX_PASTE_CHARS
    assert f'maxlength="{tryit.MAX_PASTE_CHARS}"' in (ROOT / "site" / "index.html").read_text(encoding="utf-8")


def test_cpython_reference_masks_and_limits(tmp_path):
    path = tmp_path / "in.json"
    path.write_text(json.dumps(SAMPLE_INPUTS), encoding="utf-8")
    out = cpython_reference(path)
    assert out["secret"]["diagnosis"]["root_cause"] == "signature_mismatch"
    assert "sk_live_abcdef" not in json.dumps(out["secret"]) and "ops@example.com" not in json.dumps(out["secret"])
    assert out["ssrf"]["diagnosis"]["root_cause"] == "wrong_endpoint"
    assert "error" in out["empty"] and "at most 20,000" in out["too_long"]["error"]


def test_harness_matches_the_recorded_offline_eval_on_pasted_only_cases(tmp_path):
    """Ties the page's pasted-only figure to the code it ships: the harness answers as the eval recorded."""
    cases = [json.loads(line) for line in (ROOT / "evals" / "cases.jsonl").read_text(encoding="utf-8").splitlines()
             if line.strip()]
    pasted = {c["id"]: c["incident"]["pasted_text"] for c in cases if "pasted_only" in c["tags"]}
    results = json.loads((ROOT / "evals" / "results" / "latest.json").read_text(encoding="utf-8"))
    recorded = {r["case"]: r["predicted"] for r in results["cases"]["offline"] if r["case"] in pasted}
    assert len(pasted) >= 20 and recorded.keys() == pasted.keys()
    path = tmp_path / "in.json"
    path.write_text(json.dumps(pasted), encoding="utf-8")
    out = cpython_reference(path)
    assert {k: v["diagnosis"]["root_cause"] for k, v in out.items()} == recorded


def test_pyodide_gives_identical_answers_on_all_130_cases(site, tmp_path):
    node = shutil.which("node")
    if node is None:
        if os.environ.get("CI"):
            pytest.fail("node is needed for the parity test in CI")
        pytest.skip("node not installed")
    path = tmp_path / "in.json"
    path.write_text(json.dumps(inputs()), encoding="utf-8")
    expected = cpython_reference(path)
    run = subprocess.run([node, str(ROOT / "site" / "parity.mjs"), str(site), str(path)],
                         capture_output=True, text=True, encoding="utf-8", timeout=600)
    assert run.returncode == 0, run.stderr[-2000:]
    actual = json.loads(run.stdout)
    assert actual.keys() == expected.keys()
    differing = [k for k in expected if actual[k] != expected[k]]
    assert differing == [], differing[:5]


def test_page_loads_nothing_from_other_hosts(site):
    html = (site / "index.html").read_text(encoding="utf-8")
    assert "default-src 'self'" in html and "connect-src 'self'" in html
    for name in ("index.html", "app.js"):
        text = (site / name).read_text(encoding="utf-8")
        for tag in re.findall(r"<(?:script|link|img|iframe)[^>]*>", text):
            assert "http" not in tag, tag  # every asset is a relative path on this site
        assert "fetch(\"http" not in text and "import(\"http" not in text
    for name in ("style.css", "site.css"):
        css = (site / name).read_text(encoding="utf-8")
        assert "url(http" not in css.replace(" ", "") and "@import" not in css, name
    js = (site / "app.js").read_text(encoding="utf-8")
    assert "innerHTML" not in js  # everything is rendered as text
    assert "analytics" not in js.lower() and "gtag" not in js


def test_figures_match_the_recorded_results_and_no_withdrawn_number(site):
    data = json.loads((site / "benchmark.json").read_text(encoding="utf-8"))
    results = json.loads((ROOT / "evals" / "results" / "latest.json").read_text(encoding="utf-8"))
    assert data["claude_mean_accuracy"] == results["heldout"]["claude"]["accuracy"] == 0.918
    assert data["offline_accuracy"] == results["heldout"]["offline"]["accuracy"] == 0.768
    run1 = {r["case"]: r["predicted"] for r in results["cases"]["claude#run1"] if r["split"] == "heldout"}
    assert len(data["cases"]) == 69 and all(c["claude"]["root_cause"] == run1[c["id"]] for c in data["cases"])
    offline = {r["case"]: r["predicted"] for r in results["cases"]["offline"] if r["split"] == "heldout"}
    labels = {json.loads(line)["id"]: json.loads(line)["label"]
              for line in (ROOT / "evals" / "cases.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()}
    for c in data["cases"]:
        assert c["label"] == labels[c["id"]] and c["offline"]["root_cause"] == offline[c["id"]], c["id"]
    assert any(c["claude"]["root_cause"] != c["label"] for c in data["cases"])  # misses are included
    for name in ("index.html", "app.js", "benchmark.json"):
        assert "96%" not in (site / name).read_text(encoding="utf-8")
