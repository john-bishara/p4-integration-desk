"""Build the static "Try it" site (GitHub Pages) into _site/.

    python scripts/build_site.py [out_dir]

- engine.zip: the desk's own offline-engine files, copied byte for byte, plus site/browser_engine.py.
- benchmark.json: the 69 held-out incidents with recorded Claude run-1 answers (desk/showcase/heldout.json).
- pyodide/: a pinned Pyodide release, checked against npm's published sha512 and served from the same origin,
  so the page loads nothing from any other host.
"""
import base64
import hashlib
import io
import json
import shutil
import sys
import tarfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE_SRC = ROOT / "site"
CACHE = ROOT / ".cache"
PYODIDE_VERSION = "314.0.8"
PYODIDE_URL = f"https://registry.npmjs.org/pyodide/-/pyodide-{PYODIDE_VERSION}.tgz"
PYODIDE_SHA512 = "74Wq1kXOC+CCEzAfxuRAO701nAcCMLjf8NrwvWpu8S41dVMXwXmLQ05dYB+F4e46AdnGo0oq7YHSVUpHsoarLQ=="
PYODIDE_FILES = ["pyodide.mjs", "pyodide.asm.mjs", "pyodide.asm.wasm", "python_stdlib.zip", "pyodide-lock.json"]
ENGINE_FILES = ["desk/__init__.py", "desk/config.py", "desk/masking.py", "desk/redact.py", "desk/signatures.py",
                "desk/payload_schema.py", "desk/tools.py", "desk/diagnose/__init__.py", "desk/diagnose/models.py",
                "desk/diagnose/offline.py"]
ENGINE_GLOBS = ["desk/provider_docs/*.md", "desk/schemas/*.json"]


def pyodide_tarball() -> bytes:
    """Download once (cached in .cache/) and refuse anything that does not match the pinned checksum."""
    path = CACHE / f"pyodide-{PYODIDE_VERSION}.tgz"
    if not path.exists():
        CACHE.mkdir(exist_ok=True)
        with urllib.request.urlopen(PYODIDE_URL, timeout=120) as r:  # noqa: S310 (fixed https URL)
            path.write_bytes(r.read())
    data = path.read_bytes()
    digest = base64.b64encode(hashlib.sha512(data).digest()).decode()
    if digest != PYODIDE_SHA512:
        path.unlink()
        raise SystemExit(f"pyodide {PYODIDE_VERSION}: checksum mismatch, refusing to build")
    return data


def engine_paths() -> list[str]:
    paths = list(ENGINE_FILES)
    for pattern in ENGINE_GLOBS:
        paths += sorted(p.relative_to(ROOT).as_posix() for p in ROOT.glob(pattern))
    return paths


def build_engine_zip(out: Path) -> dict[str, str]:
    hashes = {}
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for rel in engine_paths():
            data = (ROOT / rel).read_bytes()
            z.writestr(rel, data)
            hashes[rel] = hashlib.sha256(data).hexdigest()
        data = (SITE_SRC / "browser_engine.py").read_bytes()
        z.writestr("browser_engine.py", data)
        hashes["browser_engine.py"] = hashlib.sha256(data).hexdigest()
    return hashes


def benchmark() -> dict:
    """The held-out incidents and the measured figures the page quotes (all from recorded results)."""
    show = json.loads((ROOT / "desk" / "showcase" / "heldout.json").read_text(encoding="utf-8"))
    results = json.loads((ROOT / "evals" / "results" / "latest.json").read_text(encoding="utf-8"))
    cases = {json.loads(line)["id"]: json.loads(line)
             for line in (ROOT / "evals" / "cases.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()}
    pasted = [r for r in results["cases"]["offline"]
              if r["split"] == "heldout" and "pasted_only" in cases[r["case"]]["tags"]]
    keep = ("root_cause", "confidence", "evidence", "customer_reply", "escalation_note", "missing_info",
            "tool_calls", "latency_ms", "usage")
    return {
        "source": show["source"], "run_at": show["run_at"], "models": show["models"],
        "heldout_cases": show["heldout_cases"], "claude_mean_accuracy": show["claude_mean_accuracy"],
        "claude_accuracy_min": show["claude_accuracy_min"], "claude_accuracy_max": show["claude_accuracy_max"],
        "offline_accuracy": show["offline_accuracy"],
        "offline_pasted_only": {"correct": sum(r["correct"] for r in pasted), "cases": len(pasted)},
        "cases": [{**{k: c[k] for k in ("id", "lang", "tags", "label", "has_delivery", "customer_message",
                                          "pasted_text", "offline")},
                   "claude": {k: c["claude"][k] for k in keep}} for c in show["cases"]],
    }


def main(out: Path) -> int:
    from desk.diagnose.models import ROOT_CAUSES  # labels for the page, from the same source as the server
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    for name in ("index.html", "app.js", "site.css"):
        shutil.copy2(SITE_SRC / name, out / name)
    shutil.copy2(ROOT / "desk" / "static" / "style.css", out / "style.css")
    (out / ".nojekyll").write_text("", encoding="utf-8")
    hashes = build_engine_zip(out / "engine.zip")
    data = benchmark()
    data["causes"] = {k: v["label"] for k, v in ROOT_CAUSES.items()}
    (out / "benchmark.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with tarfile.open(fileobj=io.BytesIO(pyodide_tarball()), mode="r:gz") as tar:
        (out / "pyodide").mkdir()
        for name in PYODIDE_FILES:
            (out / "pyodide" / name).write_bytes(tar.extractfile(f"package/{name}").read())
    (out / "manifest.json").write_text(json.dumps({"pyodide": PYODIDE_VERSION, "engine_sha256": hashes},
                                                  indent=1), encoding="utf-8")
    total = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    first = sum((out / n).stat().st_size for n in ("index.html", "app.js", "site.css", "style.css", "benchmark.json"))
    print(f"built {out}: {total / 1e6:.1f} MB in total; first view {first / 1e3:.0f} KB; "
          f"the engine ({(total - first) / 1e6:.1f} MB) loads only when a visitor diagnoses a paste")
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    sys.exit(main(Path(sys.argv[1]) if len(sys.argv) > 1 else ROOT / "_site"))
