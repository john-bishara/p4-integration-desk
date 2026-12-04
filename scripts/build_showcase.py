"""Build desk/showcase/heldout.json: the held-out benchmark incidents with recorded Claude answers.

The public "Try it" page shows these instead of calling the API. Each entry comes from replaying the
recorded live run 1 (evals/cassettes/claude-run1/), so no API key and no spend are involved; the offline
rules engine's answer is stored next to it for comparison. Re-run after a new live eval:

    python scripts/build_showcase.py
"""
import asyncio
import json
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desk.app import create_app  # noqa: E402
from desk.config import Settings  # noqa: E402
from desk.diagnose.engines import run_engine  # noqa: E402
from desk.diagnose.models import Incident  # noqa: E402
from desk.masking import mask  # noqa: E402
from evals.run import build, eval_settings, load_cases  # noqa: E402

OUT = ROOT / "desk" / "showcase" / "heldout.json"
RUN = 1
KEEP = ("root_cause", "confidence", "evidence", "customer_reply", "escalation_note", "missing_info", "tool_calls",
        "latency_ms", "usage", "error")


async def diagnose_case(case: dict, engine: str) -> dict:
    with tempfile.TemporaryDirectory() as tmp:
        app = create_app(eval_settings(Settings(), str(Path(tmp) / "eval.db"), "replay"))
        try:
            target = await build(app, case["setup"])
            inc = case["incident"]
            delivery = target if inc.get("delivery") == "target" else inc.get("delivery")
            incident = Incident(id=1, delivery_id=delivery, pasted_text=inc.get("pasted_text"),
                                customer_message=inc.get("customer_message"))
            case_text = json.dumps({k: case[k] for k in ("id", "setup", "incident")}, sort_keys=True)
            d = await run_engine(engine, incident, app, case_text=case_text, run=RUN)
        finally:
            app.state.db.conn.close()
    return {k: v for k, v in d.to_dict().items() if k in KEEP}


async def main() -> int:
    results = json.loads((ROOT / "evals" / "results" / "latest.json").read_text(encoding="utf-8"))
    held = results["heldout"]["claude"]
    entries = []
    for case in [c for c in load_cases() if c["split"] == "heldout"]:
        claude = await diagnose_case(case, "claude")
        if claude.get("error", "") and claude["error"].startswith("CassetteMissing"):
            raise SystemExit(f"{case['id']}: no recording for run {RUN}; run the live eval first")
        offline = await diagnose_case(case, "offline")
        inc = case["incident"]
        entries.append({
            "id": case["id"], "lang": case["lang"], "tags": case["tags"], "category": case["category"],
            "label": case["label"], "has_delivery": inc.get("delivery") is not None,
            "customer_message": mask(inc.get("customer_message") or ""),
            "pasted_text": mask(inc.get("pasted_text") or ""),
            "claude": claude, "offline": {"root_cause": offline["root_cause"], "confidence": offline["confidence"]},
        })
        print(f"{case['id']}: label {case['label']}, claude {claude['root_cause']}, offline {offline['root_cause']}")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps({
        "source": f"replay of recorded live run {RUN} of {len(held['runs'])} (evals/cassettes/claude-run{RUN}/)",
        "run_at": results["run_at"], "models": results["models"],
        "heldout_cases": results["split"]["heldout"],
        "claude_mean_accuracy": held["accuracy"], "claude_accuracy_min": held["accuracy_min"],
        "claude_accuracy_max": held["accuracy_max"], "claude_accuracy_ci95": held["accuracy_ci95"],
        "offline_accuracy": results["heldout"]["offline"]["accuracy"],
        "cases": entries,
    }, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"wrote {OUT.relative_to(ROOT)} ({len(entries)} cases)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
