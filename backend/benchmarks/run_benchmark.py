"""Run v1's frozen 130-case benchmark through the v2 LangGraph triage graph (DESIGN §8).

    cd backend
    uv run python -m benchmarks.run_benchmark --engines offline --runs 1 --embedder fake --limit 20 \
        --database-url postgresql+asyncpg://.../p4bench
    uv run python -m benchmarks.run_benchmark --engines baseline,lookup,offline,claude_v1_replay --runs 3 \
        --embedder fastembed --database-url postgresql+asyncpg://...

For every case, engine and run: v1's builder sets up the scenario in a throwaway v1 app, the case is mirrored into
one v2 delivery row (see `v1_adapter`), and the v2 graph runs extract → retrieve → diagnose_tools → classify →
gate on a fresh in-memory checkpointer. It stops at the approval interrupt: no human approves inside a benchmark.

The run re-ingests the runbooks into the target database, replacing every runbook chunk. So `--embedder fake`
needs `--database-url` given explicitly (or a default database whose name contains "test" or "bench"): hash
vectors must never silently replace an app database's real embeddings.

`claude_v1_replay` replays v1's recorded cassettes from evals/cassettes (never a live call; a missing cassette is
an error row). It is v1 parity, not a v2 measurement. Results go to backend/benchmarks/results/ only; nothing is
ever written under evals/results/.

`claude_v2` is the only engine that can spend money: the production `ClaudeClassifier` on `anthropic_model`
(claude-sonnet-5-5), wrapped like production in `UnsignedUsesRules`, with `InProcessDiagnostics` over the mirrored
v2 delivery row (the same row every engine's case produces; no case text, label or v1 store reaches it). It needs
`--live` and a `--max-cost-usd` cap (default 0). The key is read from the repo .env only when --live is given and
is passed straight to the client, never to the environment or the output. Every call is metered
(`benchmarks.cost_meter`); the run stops before a call that could exceed the cap and writes the partial result
with `aborted_at_cap: true`. Its rows are written after every case, so a crash keeps what was paid for.

    uv run python -m benchmarks.run_benchmark --engines claude_v2 --runs 1 --embedder fastembed --live \
        --max-cost-usd 3.50 --database-url postgresql+asyncpg://.../p4bench

`--mirror v2` (claude_v2 only; default `v1` is the behaviour above) adds the fair-evidence path: the classifier
also sees `receiver_records`, the outputs of v1's own read-only tools for the incident plus the customer message
and full pasted text (mirror rule v2 in `v1_adapter`). Every results file records `mirror`, the rule text in
force (`mirror_rule`) and `prompt_sha256` of backend/prompts/diagnose_v2.md.

`--dataset semisynth` (default `v1`: the frozen 130 cases above, unchanged) runs the frozen semi-synthetic set
p4-semisynth-v1 instead (backend/benchmarks/semisynth: real MIT-licensed provider payloads and error formats plus
one injected fault per case; built by `semisynth.builder` in the same throwaway v1 app). Same graph, engines,
metrics, mirrors, cost meter and results format; claude_v1_replay has no recordings for it and is refused. Every
results file records `dataset_name`, `cases_file` and `cases_sha256` (text-mode sha256 of the cases file).

`--dataset semisynth2` runs p4-semisynth-v2 (backend/benchmarks/semisynth/frozen_v2): a pure held-out set built
the same way from provider material v1 never used (no shared event type, Stripe resource, REST tag or template).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import math
import os
import statistics
import sys
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from benchmarks.cost_meter import PRICES_PER_MTOK, CostCapReached, MeteredClient
from benchmarks.v1_adapter import (
    REPO_ROOT,
    V1Diagnostics,
    V1EngineClassifier,
    WithReceiverRecords,
    build_case,
    close_case,
    mirror_delivery,
    mirror_rule,
    receiver_records,
)

BACKEND = Path(__file__).resolve().parents[1]
RESULTS = BACKEND / "benchmarks" / "results"
FORBIDDEN_OUT = (REPO_ROOT / "evals" / "results").resolve()
ENGINES = ["baseline", "lookup", "offline", "claude_v1_replay", "claude_v2"]
LABELS = {
    "claude_v1_replay": "v1 parity (replayed v1 recordings, not a v2 measurement)",
    "claude_v2": "live Claude via the v2 production classifier (paid; unsigned deliveries answered by the rules)",
}
LIVE_ENGINES = {"claude_v2"}
ENV_FILE = REPO_ROOT / ".env"
SPLITS = ("all", "dev", "heldout")
WHAT = {
    "v1": "v1's frozen benchmark cases run through the v2 triage graph (DESIGN §8); stops at the gate",
    "semisynth": "semi-synthetic benchmark p4-semisynth-v1 (real provider material + one injected fault per case) "
    "run through the v2 triage graph; stops at the gate",
    "semisynth2": "held-out semi-synthetic benchmark p4-semisynth-v2 (provider material p4-semisynth-v1 never used + "
    "one injected fault per case) run through the v2 triage graph; stops at the gate",
}
MIRRORS = ("v1", "v2")  # v1: one mirrored v2 row (the default, as measured on 8 Dec); v2: plus receiver_records
DATASETS = ("v1", "semisynth", "semisynth2")  # v1: evals/cases.jsonl (default); semisynth: semisynth/frozen;
# semisynth2: semisynth/frozen_v2
RATE_KEYS = ("accuracy", "auto_approve_rate", "auto_approved_precision", "escalation_rate", "rag_hit_at_3")


def load_cases(dataset: str = "v1") -> list[dict[str, Any]]:
    if dataset == "semisynth":
        from benchmarks.semisynth.builder import load_cases as load_semisynth

        return load_semisynth()
    if dataset == "semisynth2":
        from benchmarks.semisynth.builder import CASES_V2_FILE
        from benchmarks.semisynth.builder import load_cases as load_semisynth

        return load_semisynth(CASES_V2_FILE)
    lines = (REPO_ROOT / "evals" / "cases.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def dataset_info(dataset: str) -> dict[str, Any]:
    """Name, cases file and its text-mode sha256 (CRLF checkouts hash the same) for the results file."""
    from benchmarks.semisynth.builder import CASES_FILE, PAYLOADS_FILE, text_sha256

    if dataset == "semisynth":
        from benchmarks.semisynth.generate import DATASET

        return {
            "dataset_name": DATASET,
            "cases_file": CASES_FILE.relative_to(REPO_ROOT).as_posix(),
            "cases_sha256": text_sha256(CASES_FILE),
            "payloads_sha256": text_sha256(PAYLOADS_FILE),
            "provenance": "semi-synthetic: real provider payloads / error formats plus one injected fault per case",
        }
    if dataset == "semisynth2":
        from benchmarks.semisynth.builder import CASES_V2_FILE, PAYLOADS_V2_FILE
        from benchmarks.semisynth.generate_v2 import DATASET as DATASET_V2

        return {
            "dataset_name": DATASET_V2,
            "cases_file": CASES_V2_FILE.relative_to(REPO_ROOT).as_posix(),
            "cases_sha256": text_sha256(CASES_V2_FILE),
            "payloads_sha256": text_sha256(PAYLOADS_V2_FILE),
            "provenance": "semi-synthetic: real provider payloads / error formats plus one injected fault per case",
        }
    cases_file = REPO_ROOT / "evals" / "cases.jsonl"
    return {"dataset_name": "v1-frozen", "cases_file": "evals/cases.jsonl", "cases_sha256": text_sha256(cases_file)}


# ---------- metrics ----------


def wilson(successes: float, n: int, z: float = 1.96) -> tuple[float, float]:
    """95% Wilson score interval for a proportion of n cases."""
    if n == 0:
        return 0.0, 0.0
    p = successes / n
    centre = (p + z * z / (2 * n)) / (1 + z * z / n)
    half = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return round(centre - half, 3), round(centre + half, 3)


def _rate(num: int, den: int) -> float | None:
    return round(num / den, 3) if den else None


def split_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Metrics of one engine, one run, one split. An error row is never correct (it still counts as a case)."""
    n = len(rows)
    correct = sum(1 for r in rows if r["correct"] and not r.get("error"))
    approved = [r for r in rows if r["route"] == "approve"]
    rag = [r["rag_hit_at_3"] for r in rows if r["rag_hit_at_3"] is not None]
    return {
        "cases": n,
        "accuracy": _rate(correct, n),
        "accuracy_ci95": wilson(correct, n),
        "auto_approve_rate": _rate(len(approved), n),
        "auto_approved_precision": _rate(
            sum(1 for r in approved if r["correct"] and not r.get("error")), len(approved)
        ),
        "auto_approved": len(approved),
        "escalation_rate": _rate(n - len(approved), n),
        "rag_hit_at_3": _rate(sum(1 for h in rag if h), len(rag)),
        "rag_cases": len(rag),
        "p50_latency_ms": round(statistics.median(r["latency_ms"] for r in rows), 1) if rows else None,
        "errors": sum(1 for r in rows if r.get("error")),
    }


def summarise(per_run: list[dict[str, Any]]) -> dict[str, Any]:
    """Mean and range over runs; Wilson CI on the mean accuracy over the split's case count."""
    out: dict[str, Any] = {"runs": per_run, "cases": per_run[0]["cases"] if per_run else 0}
    for key in (*RATE_KEYS, "p50_latency_ms"):
        values = [m[key] for m in per_run if m[key] is not None]
        out[key] = round(statistics.mean(values), 3) if values else None
        out[f"{key}_min"] = min(values) if values else None
        out[f"{key}_max"] = max(values) if values else None
    n = out["cases"]
    out["accuracy_ci95"] = wilson((out["accuracy"] or 0.0) * n, n)
    out["errors"] = sum(m["errors"] for m in per_run)
    return out


def build_metrics(rows: list[dict[str, Any]], engines: list[str], runs: int) -> dict[str, Any]:
    metrics: dict[str, Any] = {}
    for engine in engines:
        metrics[engine] = {}
        if engine in LABELS:
            metrics[engine]["label"] = LABELS[engine]
        for split in SPLITS:
            per_run = []
            for run in range(1, runs + 1):
                subset = [
                    r
                    for r in rows
                    if r["engine"] == engine and r["run"] == run and (split == "all" or r["split"] == split)
                ]
                per_run.append(split_metrics(subset))
            metrics[engine][split] = summarise(per_run)
    return metrics


def _pct(v: float | None) -> str:
    return "n/a" if v is None else f"{100 * v:.1f}%"


def _rng(m: dict[str, Any], key: str) -> str:
    lo, hi = m.get(f"{key}_min"), m.get(f"{key}_max")
    return "" if lo is None or hi is None or lo == hi else f" ({100 * lo:.0f}-{100 * hi:.0f})"


def markdown_table(report: dict[str, Any]) -> str:
    lines = [
        "| engine | split | n | accuracy (range) | 95% CI | auto-approve | precision of auto-approved | "
        "escalated | rag hit@3 | p50 ms | errors |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for engine, by_split in report["metrics"].items():
        name = f"{engine} *" if engine in LABELS else engine
        for split in SPLITS:
            m = by_split[split]
            lo, hi = m["accuracy_ci95"]
            ci = f"{100 * lo:.0f}-{100 * hi:.0f}%" if m["cases"] else "n/a"
            lines.append(
                f"| {name} | {split} | {m['cases']} | {_pct(m['accuracy'])}{_rng(m, 'accuracy')} | {ci} | "
                f"{_pct(m['auto_approve_rate'])} | "
                f"{_pct(m['auto_approved_precision'])} | {_pct(m['escalation_rate'])} | {_pct(m['rag_hit_at_3'])} | "
                f"{m['p50_latency_ms']} | {m['errors']} |"
            )
    for engine, label in LABELS.items():
        if engine in report["metrics"]:
            lines.append(f"\n\\* {engine}: {label}")
    return "\n".join(lines)


# ---------- running ----------


class _NullPipeline:
    def publish(self, *a: Any) -> None: ...
    def rpush(self, *a: Any) -> None: ...
    def expire(self, *a: Any) -> None: ...

    async def execute(self) -> list[Any]:
        return []


class NullRedis:
    """The graph publishes progress events; nobody watches a benchmark, so they go nowhere."""

    def pipeline(self, transaction: bool = False) -> _NullPipeline:
        return _NullPipeline()


class _RecordingClassifier:
    """Keeps the raw verdict the wrapped classifier returned (before R16 grounding) for the row."""

    def __init__(self, inner: Any) -> None:
        self._inner = inner
        self.raw: dict[str, Any] | None = None

    async def classify(self, state: Any) -> dict[str, Any]:
        self.raw = await self._inner.classify(state)
        return self.raw


def _refuse_dns(host: str, port: int) -> Any:
    raise OSError("benchmark: no network probes")  # mirrored rows carry no endpoint_url; belt and braces


async def run_one(
    case: dict[str, Any],
    engine: str,
    run: int,
    *,
    sm: Any,
    embedder: Any,
    tag: str,
    live: Any = None,
    mirror_mode: str = "v1",
    dataset: str = "v1",
) -> dict[str, Any]:
    row = await _run_one(case, engine, run, sm=sm, embedder=embedder, tag=tag, live=live, mirror_mode=mirror_mode,
                         dataset=dataset)  # fmt: skip
    if dataset != "v1":
        row.update({"recipe": case["recipe"], "framing": case["framing"], "source": case["source"]})
    return row


async def _run_one(
    case: dict[str, Any],
    engine: str,
    run: int,
    *,
    sm: Any,
    embedder: Any,
    tag: str,
    live: Any,
    mirror_mode: str,
    dataset: str,
) -> dict[str, Any]:
    from cryptography.fernet import Fernet
    from langgraph.checkpoint.memory import InMemorySaver

    from p4desk.agent.graph import GraphDeps, build_graph
    from p4desk.db.models import Provider
    from p4desk.db.repositories import create_workspace, insert_delivery

    if dataset in ("semisynth", "semisynth2"):  # the builder reads each case's payloads by its "dataset"
        from benchmarks.semisynth.builder import build_case as build_semisynth

        app, incident, case_text = await build_semisynth(case)
    else:
        app, incident, case_text = await build_case(case)
    try:
        mirror = mirror_delivery(app, incident)
        async with sm() as s:
            # One workspace per case: the provider inspector looks at earlier deliveries of the same workspace
            # (last_valid_delivery_at), so a shared workspace would leak other cases' deliveries into this one.
            ws_name = f"benchmark-{tag}-{engine}-{run}-{case['id']}"
            ws = await create_workspace(s, ws_name, {}, Fernet.generate_key().decode())
            d = await insert_delivery(
                s,
                workspace_id=ws.id,
                provider=Provider(mirror["provider"]),
                external_delivery_id=f"bench:{tag}:{engine}:{run}:{case['id']}",
                signature_valid=mirror["signature_valid"],
                signature_reason=mirror["signature_reason"],
                headers=mirror["headers"],
                payload=mirror["payload"],
                http_status=mirror["http_status"],
            )
            assert d is not None, "benchmark delivery ids are unique per (tag, engine, run, case)"
            await s.commit()
        classifier: Any
        if engine == "claude_v2":
            from p4desk.agent.classifiers import UnsignedUsesRules
            from p4desk.agent.mcp_client import InProcessDiagnostics

            calls_before = len(live.meter.records)
            claude = live.make_classifier()
            inner: Any = claude
            if mirror_mode == "v2":  # mirror rule v2: the classifier also sees v1's tool outputs for this incident
                inner = WithReceiverRecords(claude, await receiver_records(app, incident))
            classifier = _RecordingClassifier(UnsignedUsesRules(inner))
            diagnostics: Any = InProcessDiagnostics(sm, resolver=_refuse_dns)
        else:
            classifier = V1EngineClassifier(engine, app, incident, case_text, run)
            diagnostics = V1Diagnostics()
        deps = GraphDeps(
            sessionmaker=sm, embedder=embedder, diagnostics=diagnostics, classifier=classifier, redis=NullRedis()
        )
        graph = build_graph(deps, InMemorySaver())
        config = {"configurable": {"thread_id": str(d.id)}}
        started = time.perf_counter()
        await graph.ainvoke({"delivery_id": str(d.id), "correlation_id": uuid.uuid4().hex}, config)
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        values = (await graph.aget_state(config)).values
    finally:
        close_case(app)
    verdict = values["verdict"]
    label = case["label"]
    citations = values.get("citations") or []
    if engine == "claude_v2":
        calls = live.meter.records[calls_before:]
        outcome = claude.last_outcome  # None: UnsignedUsesRules answered, no call made
        error = None if outcome in (None, "ok") else outcome
        raw = classifier.raw or {}
        return {
            **_row_common(case, engine, run, verdict, values, citations, mirror, latency_ms, error),
            "engine_predicted": raw.get("root_cause"),
            "engine_confidence": raw.get("confidence"),
            "llm_called": bool(calls),
            "llm_outcome": outcome,
            "llm_calls": calls,
            "cost_usd": round(sum(c["cost_usd"] for c in calls), 6),
            "v1_latency_ms": None,
        }
    diag = classifier.diagnosis
    error = diag.error if diag is not None else "classifier did not run"
    return {
        "case": case["id"],
        "split": case["split"],
        "lang": case["lang"],
        "category": case["category"],
        "label": label,
        "engine": engine,
        "run": run,
        "predicted": verdict["root_cause"],
        "engine_predicted": diag.root_cause if diag is not None else None,
        "correct": verdict["root_cause"] == label and not error,
        "confidence": values.get("confidence"),
        "route": values.get("route"),
        "rag_hit_at_3": None if label == "needs_human" else any(c.get("cause") == label for c in citations[:3]),
        "citation_causes": [c.get("cause") for c in citations[:3]],
        "mirror_kind": mirror["mirror_kind"],
        "latency_ms": latency_ms,
        "v1_latency_ms": diag.latency_ms if diag is not None else None,
        "error": error,
    }


def _row_common(
    case: dict[str, Any],
    engine: str,
    run: int,
    verdict: dict[str, Any],
    values: dict[str, Any],
    citations: list[dict[str, Any]],
    mirror: dict[str, Any],
    latency_ms: float,
    error: str | None,
) -> dict[str, Any]:
    label = case["label"]
    return {
        "case": case["id"],
        "split": case["split"],
        "lang": case["lang"],
        "category": case["category"],
        "label": label,
        "engine": engine,
        "run": run,
        "predicted": verdict["root_cause"],
        "correct": verdict["root_cause"] == label and not error,
        "confidence": values.get("confidence"),
        "route": values.get("route"),
        "rag_hit_at_3": None if label == "needs_human" else any(c.get("cause") == label for c in citations[:3]),
        "citation_causes": [c.get("cause") for c in citations[:3]],
        "mirror_kind": mirror["mirror_kind"],
        "latency_ms": latency_ms,
        "error": error,
    }


def _crash_row(
    case: dict[str, Any], engine: str, run: int, exc: BaseException, calls: list[dict[str, Any]]
) -> dict[str, Any]:
    """A paid run never loses its rows to one bad case: the case becomes an error row (never correct)."""
    return {
        "case": case["id"], "split": case["split"], "lang": case["lang"], "category": case["category"],
        "label": case["label"], "engine": engine, "run": run, "predicted": None, "correct": False,
        "confidence": None, "route": "escalate", "rag_hit_at_3": None, "citation_causes": [], "mirror_kind": None,
        "latency_ms": 0.0, "error": f"crash:{type(exc).__name__}", "engine_predicted": None,
        "engine_confidence": None, "llm_called": bool(calls), "llm_outcome": None, "llm_calls": calls,
        "cost_usd": round(sum(c["cost_usd"] for c in calls), 6), "v1_latency_ms": None,
    }  # fmt: skip


class LiveClaude:
    """Everything the claude_v2 engine shares across cases: one metered client, one fixed request shape."""

    def __init__(self, client: Any, cap_usd: float, model: str, max_cost_per_run: float | None = None) -> None:
        from p4desk.agent.classifiers import DEFAULT_EFFORT

        self.meter = MeteredClient(client, cap_usd)
        self.requested_max_cost_usd = cap_usd  # as passed on the command line; meter.cap_usd moves per run
        self.requested_max_cost_usd_per_run = max_cost_per_run
        self.model = model
        self.effort = DEFAULT_EFFORT
        self.max_tokens = 2048  # ClaudeClassifier's default, as in production (runner.default_deps)

    def make_classifier(self) -> Any:
        from p4desk.agent.classifiers import ClaudeClassifier

        return ClaudeClassifier(self.meter, self.model, max_tokens=self.max_tokens, effort=self.effort)

    def report(self) -> dict[str, Any]:
        return {
            "model": self.model,
            "effort": self.effort,
            "max_tokens": self.max_tokens,
            "prices_usd_per_mtok": PRICES_PER_MTOK,
            "cap_usd": self.meter.cap_usd,  # the cap in force when written (tightened per run), not the request
            "max_cost_usd": self.requested_max_cost_usd,
            "max_cost_usd_per_run": self.requested_max_cost_usd_per_run,
            "max_call_estimate_usd": round(self.meter.max_estimate_seen, 6),
            **self.meter.totals(),
        }


def _gate_defaults() -> tuple[float, float]:
    """The gate thresholds the benchmark graph runs with (GraphDeps defaults: rules engines, LLM classifier)."""
    from p4desk.agent.graph import GraphDeps

    return GraphDeps.threshold, GraphDeps.llm_threshold


def run_cap(total_cap: float, per_run: float | None, spent: float) -> float:
    """The meter's cap while one run is going: the invocation cap, tightened to spent-at-run-start + per-run cap."""
    return total_cap if per_run is None else min(total_cap, spent + per_run)


def read_api_key(env_file: Path = ENV_FILE) -> str:
    """ANTHROPIC_API_KEY from the repo .env (only called with --live). Never printed, logged or exported."""
    from dotenv import dotenv_values

    key = (dotenv_values(env_file).get("ANTHROPIC_API_KEY") or "").strip()
    if not key:
        raise SystemExit(f"--live: ANTHROPIC_API_KEY is not set in {env_file}")
    return key


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--engines", default="baseline,lookup,offline")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--embedder", choices=["fastembed", "fake"], default="fastembed")
    p.add_argument("--limit", type=int, default=None, help="first N cases (file order)")
    p.add_argument("--split", choices=["all", "dev", "heldout"], default="all")
    p.add_argument(
        "--dataset", choices=DATASETS, default="v1", help="v1 (default): evals/cases.jsonl; semisynth; semisynth2"
    )
    p.add_argument("--out", default=None, help="default: backend/benchmarks/results/<date>-<engines>.json")
    p.add_argument("--database-url", default=None, help="migrated Postgres (default: DATABASE_URL or settings)")
    p.add_argument("--live", action="store_true", help="allow paid calls (claude_v2 only); reads the key from .env")
    p.add_argument("--max-cost-usd", type=float, default=0.0, help="hard spend cap for live engines (default 0)")
    p.add_argument("--max-cost-usd-per-run", type=float, default=None, help="optional extra cap on each run")
    p.add_argument(
        "--mirror",
        choices=MIRRORS,
        default="v1",
        help="v1 (default): one mirrored v2 row; v2: claude_v2 also sees v1's tool outputs (receiver_records)",
    )
    args = p.parse_args(argv)
    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    unknown = [e for e in engines if e not in ENGINES]
    if unknown or not engines:
        p.error(f"unknown engines {unknown}; choose from {ENGINES}")
    args.engine_list = engines
    live = [e for e in engines if e in LIVE_ENGINES]
    if live and not args.live:
        p.error(f"{live} make paid API calls: pass --live (and a --max-cost-usd cap)")
    if live and args.max_cost_usd <= 0:
        p.error("--max-cost-usd must be > 0 for a live engine (default 0 spends nothing)")
    if args.live and not live:
        p.error("--live only applies to claude_v2")
    if args.runs < 1:
        p.error("--runs must be >= 1")
    if args.dataset != "v1" and "claude_v1_replay" in engines:
        p.error(f"claude_v1_replay replays v1 recordings: there are none for --dataset {args.dataset}")
    if args.mirror != "v1" and "claude_v2" not in engines:
        p.error("--mirror v2 only changes claude_v2 (v1 engines read v1's store with their own tools)")
    if args.embedder == "fake" and args.database_url is None and not is_scratch_database(default_database_url()):
        p.error(
            "--embedder fake re-ingests the runbooks with hash vectors: pass --database-url explicitly "
            "(or use a default DATABASE_URL whose database name contains 'test' or 'bench')"
        )
    if args.out is None:
        prefix = "" if args.dataset == "v1" else f"{args.dataset}-"
        args.out = str(RESULTS / f"{datetime.now(UTC):%Y-%m-%d}-{prefix}{'-'.join(engines)}.json")
    out = Path(args.out).resolve()
    if out == FORBIDDEN_OUT or FORBIDDEN_OUT in out.parents:
        p.error("never write under evals/results/ (v1's frozen results)")
    return args


def prompt_sha256() -> str:
    """sha256 (UTF-8) of the system prompt text sent to the model: backend/prompts/diagnose_v2.md as read by
    `load_prompt` (text mode, so it does not change when git rewrites the file's line endings)."""
    from p4desk.agent.classifiers import load_prompt

    return hashlib.sha256(load_prompt().encode("utf-8")).hexdigest()


def is_scratch_database(url: str) -> bool:
    from sqlalchemy.engine import make_url

    name = (make_url(url).database or "").lower()
    return "test" in name or "bench" in name


def default_database_url() -> str:
    """DATABASE_URL from the environment, else the settings default. The repo .env is never read here."""
    from p4desk.core.config import Settings

    return os.environ.get("DATABASE_URL") or str(Settings.model_fields["database_url"].default)


REPLACE_ATTEMPTS = 5
REPLACE_BACKOFF_S = 0.2  # doubles each attempt; Windows refuses os.replace while a reader holds the file open


def _write_report(out: Path, report: dict[str, Any], final: bool = False) -> Path | None:
    """Atomic write (tmp + os.replace) with retries. A mid-run failure only warns (a paid run must not die on a
    locked file); a final failure writes a sibling fallback file and says where. Returns the path written."""
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(out.suffix + ".tmp")
    tmp.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    last: OSError | None = None
    for attempt in range(REPLACE_ATTEMPTS):
        try:
            os.replace(tmp, out)
            return out
        except OSError as exc:  # PermissionError on Windows when a reader has `out` open
            last = exc
            time.sleep(REPLACE_BACKOFF_S * 2**attempt)
    print(f"warning: could not replace {out} after {REPLACE_ATTEMPTS} attempts: {last}", flush=True)
    if not final:
        return None
    fallback = out.with_name(f"{out.stem}.{datetime.now(UTC):%H%M%S}.fallback{out.suffix}")
    fallback.write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"final report written to fallback path: {fallback}", flush=True)
    return fallback


async def main_async(argv: list[str] | None = None, anthropic_client: Any = None) -> int:
    from p4desk.db.session import make_engine, make_sessionmaker
    from p4desk.rag.doc_ingestor import ingest_dir
    from p4desk.rag.embedder import FakeEmbedder, FastEmbedder

    args = parse_args(argv)
    cases = load_cases() if args.dataset == "v1" else load_cases(args.dataset)  # v1 call unchanged
    if args.split != "all":
        cases = [c for c in cases if c["split"] == args.split]
    if args.limit:
        cases = cases[: args.limit]
    embedder = FakeEmbedder() if args.embedder == "fake" else FastEmbedder()
    engine = make_engine(args.database_url or default_database_url())
    sm = make_sessionmaker(engine)
    started = time.perf_counter()
    tag = uuid.uuid4().hex[:12]
    rows: list[dict[str, Any]] = []
    live: LiveClaude | None = None
    if args.live:
        from p4desk.core.config import Settings

        model = str(Settings.model_fields["anthropic_model"].default)  # the project's model; .env cannot change it
        if anthropic_client is None:
            import anthropic

            from p4desk.agent.runner import LIVE_CLIENT_TIMEOUT_S

            anthropic_client = anthropic.AsyncAnthropic(
                api_key=read_api_key(), max_retries=0, timeout=LIVE_CLIENT_TIMEOUT_S
            )  # tenacity owns the retries, as in production
        live = LiveClaude(anthropic_client, args.max_cost_usd, model, args.max_cost_usd_per_run)
    out = Path(args.out)
    aborted = False
    chunks = 0

    def report_now(final: bool) -> dict[str, Any]:
        r: dict[str, Any] = {
            "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "what": WHAT[args.dataset],
            **dataset_info(args.dataset),
            "engines": args.engine_list,
            "labels": {e: LABELS[e] for e in args.engine_list if e in LABELS},
            "runs": args.runs,
            "embedder": args.embedder,
            "limit": args.limit,
            "split_filter": args.split,
            "dataset": {s: sum(1 for c in cases if s == "all" or c["split"] == s) for s in SPLITS},
            "runbook_chunks": chunks,
            "confidence_threshold": _gate_defaults()[0],
            "llm_confidence_threshold": _gate_defaults()[1],  # claude_v2 verdicts (DECISIONS #56); 404 rule #57
            "mirror": args.mirror,
            "mirror_rule": mirror_rule(args.mirror),
            "prompt_sha256": prompt_sha256(),
            "wall_clock_s": round(time.perf_counter() - started, 1),
        }
        if live is not None:
            r["complete"] = final and not aborted
            r["aborted_at_cap"] = aborted
            r["cost"] = live.report()
        r["metrics"] = build_metrics(rows, args.engine_list, args.runs)
        r["rows"] = rows
        return r

    try:
        async with sm() as s:
            chunks = await ingest_dir(s, embedder, BACKEND / "runbooks")
            await s.commit()
        total = len(args.engine_list) * args.runs * len(cases)
        for eng in args.engine_list:
            for run in range(1, args.runs + 1):
                if live is not None and eng in LIVE_ENGINES:
                    live.meter.cap_usd = run_cap(args.max_cost_usd, args.max_cost_usd_per_run, live.meter.spent_usd)
                for case in cases:
                    if aborted:
                        break
                    if eng in LIVE_ENGINES:
                        assert live is not None
                        before = len(live.meter.records)
                        try:
                            rows.append(
                                await run_one(
                                    case, eng, run, sm=sm, embedder=embedder, tag=tag,
                                    live=live, mirror_mode=args.mirror, dataset=args.dataset,
                                )
                            )  # fmt: skip
                        except CostCapReached as exc:
                            aborted = True
                            print(f"cost cap reached before {case['id']}: {exc}", flush=True)
                        except Exception as exc:  # paid rows are never lost to one bad case
                            rows.append(_crash_row(case, eng, run, exc, live.meter.records[before:]))
                        _write_report(out, report_now(final=False))  # durable after every paid case
                        print(
                            f"... {case['id']} {len(rows)}/{total} ${live.meter.spent_usd:.4f} "
                            f"({time.perf_counter() - started:.0f} s)",
                            flush=True,
                        )
                        continue
                    rows.append(await run_one(case, eng, run, sm=sm, embedder=embedder, tag=tag, dataset=args.dataset))
                    if len(rows) % 50 == 0:
                        print(f"... {len(rows)}/{total} ({time.perf_counter() - started:.0f} s)", flush=True)
    finally:
        await engine.dispose()
    report = report_now(final=True)
    _write_report(out, report, final=True)
    print(markdown_table(report))
    if live is not None:
        c = report["cost"]
        print(
            f"\ncost: ${c['total_usd']:.4f} over {c['calls']} calls (in {c['input_tokens']}, out {c['output_tokens']}, "
            f"cache write {c['cache_creation_input_tokens']}, cache read {c['cache_read_input_tokens']}); "
            f"aborted_at_cap={aborted}"
        )
    print(f"\n{len(rows)} graph runs in {report['wall_clock_s']} s; wrote {out}")
    return 0


def main() -> int:
    # R19: no paid calls by default. The key is removed from the environment before anything can read it; v1
    # replays cassettes only. claude_v2 with --live reads the key from .env itself and hands it to its client only.
    for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        os.environ.pop(key, None)
    import structlog

    from p4desk.core import tracing

    tracing._client = None
    tracing.keys_configured = lambda: False  # no Langfuse traces from a benchmark, whatever .env holds
    os.environ.setdefault("FASTEMBED_CACHE_PATH", str(BACKEND / ".cache" / "fastembed"))  # git-ignored
    structlog.configure(wrapper_class=structlog.make_filtering_bound_logger(logging.WARNING))
    if sys.platform == "win32":  # same loop policy as the test suite
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    return asyncio.run(main_async())


if __name__ == "__main__":
    sys.exit(main())
