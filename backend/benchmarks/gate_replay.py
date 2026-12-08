"""Re-apply a confidence-gate variant to the rows of an existing results file. Free and offline: no graph run,
no database, no LLM call.

    uv run python -m benchmarks.gate_replay benchmarks/results/2026-12-08-semisynth-free.json --split dev

Design the gate on `--split dev` only. `--split heldout` (and `all`, which contains held-out rows) is refused
unless `--post-hoc` is given, and then every report is headed "POST HOC": a held-out number computed for a gate
that was chosen after looking at results is not a held-out measurement.

Variants (production building blocks from `p4desk.agent.confidence_gate`):
- `old`: one threshold, 0.80, for every classifier; no GitHub 404 rule (the gate before DECISIONS #56).
- `threshold`: the per-classifier threshold alone (LLM rows 0.70, everything else 0.80).
- `threshold+404`: the per-classifier threshold plus the GitHub API 404 rule (the gate as shipped).

Proxy, because rows carry no delivery facts: the graph's rule reads provider, upstream status and headers. Here a
row counts as "GitHub API call answered 404" when its `mirror_kind` is `api_call` (in the mirror every API-call
row is provider github, and no API-call row carries `x-github-event`) and its status is 404. The status comes
from the semi-synthetic case file named by the results' `dataset_name` (`expect.status`, by case id); v1-dataset
rows (and any case id not found) have no status on record, so an `api_call` row there is assumed 404 (the rule
fires: pessimistic for approvals) and counted as `assumed_404`.
The proxy models the rule as measured (commit 6f39f5d: `x-github-event` alone marks a webhook; status 404 only):
it calls the gate without `signals`, which keeps that reading. The later hardening (DECISIONS #66: webhook needs
event + signature + Hookshot agent; unknown status and GitHub's 404 body also count) needs the raw headers and
payload, which rows do not carry; it only escalates more, so these figures bound the hardened gate's approvals
from above.
A row counts as the LLM classifier's when `llm_outcome == "ok"` (unsigned deliveries answered by the rules have
`llm_outcome` None and stay on 0.80). The `old` variant must reproduce every recorded route; mismatches are
reported.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

from p4desk.agent.confidence_gate import CLAUDE, gate_decision, threshold_for

BACKEND = Path(__file__).resolve().parents[1]
SEMISYNTH = BACKEND / "benchmarks" / "semisynth"
CASE_FILES = {
    "p4-semisynth-v1": SEMISYNTH / "frozen" / "cases.jsonl",
    "p4-semisynth-v2": SEMISYNTH / "frozen_v2" / "cases.jsonl",
}
LEVELS = {0.9: "high", 0.7: "medium", 0.4: "low"}
THRESHOLD = 0.80
LLM_THRESHOLD = 0.70
VARIANTS = ("old", "threshold", "threshold+404")
SPLITS = ("dev", "heldout", "all")


def semisynth_status(cases_file: Path) -> dict[str, int | None]:
    """case id → the status its target delivery records (read-only)."""
    out: dict[str, int | None] = {}
    for line in cases_file.read_text(encoding="utf-8").splitlines():
        if line.strip():
            case = json.loads(line)
            out[case["id"]] = (case.get("expect") or {}).get("status")
    return out


def proxy_facts(row: dict[str, Any], status: dict[str, int | None] | None) -> tuple[dict[str, Any], bool]:
    """Delivery facts as the gate would see them, from the row; second value: status was assumed."""
    kind = row.get("mirror_kind")
    if kind == "api_call":
        assumed = status is None or row["case"] not in status  # no status on record: assume 404 (rule fires)
        code = 404 if assumed or status is None else status[row["case"]]
        return {"provider": "github", "upstream_status": code, "headers": {}}, assumed
    if kind == "webhook":  # a GitHub webhook carries x-github-event; a Stripe one is not provider github
        return {"provider": "github", "upstream_status": None, "headers": {"x-github-event": "proxy"}}, False
    return {"provider": "github", "upstream_status": None, "headers": {}}, False


def replay_route(row: dict[str, Any], variant: str, status: dict[str, int | None] | None) -> tuple[str, bool]:
    """(route, assumed_404) for one row under one variant."""
    score = row.get("confidence")
    level = LEVELS.get(score, "unknown") if isinstance(score, float) else "unknown"
    verdict: dict[str, Any] = {"root_cause": row.get("predicted"), "confidence": level, "evidence": []}
    if row.get("predicted") is None:  # crash row: no verdict, the benchmark escalates it
        return "escalate", False
    classified_by = CLAUDE if row.get("llm_outcome") == "ok" else None
    if variant == "old":
        return gate_decision(verdict, THRESHOLD, facts={}).route, False
    bar = threshold_for(classified_by, THRESHOLD, LLM_THRESHOLD)
    if variant == "threshold":
        return gate_decision(verdict, bar, facts={}).route, False
    facts, assumed = proxy_facts(row, status)
    decision = gate_decision(verdict, bar, facts=facts)
    return decision.route, assumed and decision.note is not None


def metrics(rows: list[dict[str, Any]], routes: list[str]) -> dict[str, Any]:
    """Same definitions as run_benchmark.split_metrics: an error row is never correct but still counts."""
    n = len(rows)
    approved = [r for r, route in zip(rows, routes, strict=True) if route == "approve"]
    good = sum(1 for r in approved if r["correct"] and not r.get("error"))
    return {
        "n": n,
        "approved": len(approved),
        "auto_approve_rate": round(len(approved) / n, 3) if n else None,
        "precision": round(good / len(approved), 3) if approved else None,
        "wrong_approvals": len(approved) - good,
    }


def replay_file(path: Path, split: str, variants: tuple[str, ...] = VARIANTS) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    cases_file = CASE_FILES.get(str(data.get("dataset_name", "")))
    status = semisynth_status(cases_file) if cases_file is not None and cases_file.is_file() else None
    rows = [r for r in data["rows"] if split == "all" or r["split"] == split]
    out: dict[str, Any] = {"file": path.name, "split": split, "engines": {}}
    for engine in sorted({r["engine"] for r in rows}):
        mine = [r for r in rows if r["engine"] == engine]
        per: dict[str, Any] = {}
        for variant in variants:
            replayed = [replay_route(r, variant, status) for r in mine]
            routes = [route for route, _ in replayed]
            per[variant] = metrics(mine, routes)
            per[variant]["assumed_404"] = sum(1 for _, assumed in replayed if assumed)
            if variant == "old":
                per[variant]["route_mismatches_vs_recorded"] = sum(
                    1 for r, route in zip(mine, routes, strict=True) if r.get("route") != route
                )
        out["engines"][engine] = per
    return out


def render(report: dict[str, Any]) -> str:
    lines = [f"{report['file']}  split={report['split']}"]
    for engine, per in report["engines"].items():
        for variant, m in per.items():
            extra = ""
            if "route_mismatches_vs_recorded" in m:
                extra += f"  mismatches_vs_recorded={m['route_mismatches_vs_recorded']}"
            if m["assumed_404"]:
                extra += f"  assumed_404={m['assumed_404']}"
            lines.append(
                f"  {engine:<17} {variant:<14} n={m['n']:<4} approved={m['approved']:<4} "
                f"rate={m['auto_approve_rate']}  precision={m['precision']}  wrong={m['wrong_approvals']}{extra}"
            )
    return "\n".join(lines)


def main(argv: list[str] | None = None, out: Callable[[str], None] = print) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    p.add_argument("results", nargs="+", type=Path, help="results JSON file(s) written by run_benchmark")
    p.add_argument("--split", choices=SPLITS, required=True, help="dev for design; heldout/all need --post-hoc")
    p.add_argument("--post-hoc", action="store_true", help="allow held-out rows; the report is marked POST HOC")
    p.add_argument("--variants", default=",".join(VARIANTS), help=f"comma-separated, from {VARIANTS}")
    p.add_argument("--json", action="store_true", help="print JSON instead of the table")
    args = p.parse_args(argv)
    if args.split != "dev" and not args.post_hoc:
        p.error(f"--split {args.split} includes held-out rows: refused without --post-hoc (design on dev only)")
    variants = tuple(v.strip() for v in args.variants.split(",") if v.strip())
    if not variants or any(v not in VARIANTS for v in variants):
        p.error(f"unknown variant in {args.variants!r}; choose from {VARIANTS}")
    if args.post_hoc and args.split != "dev":
        out("POST HOC: this gate was chosen after the results were seen; these held-out figures are not a "
            "held-out measurement.")  # fmt: skip
    reports = [replay_file(path, args.split, variants) for path in args.results]
    if args.json:
        out(json.dumps({"post_hoc": bool(args.post_hoc and args.split != "dev"), "reports": reports}, indent=2))
    else:
        for report in reports:
            out(render(report))
    return 0


if __name__ == "__main__":
    sys.exit(main())
