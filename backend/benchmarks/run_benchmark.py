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
"""

from __future__ import annotations

import argparse
import asyncio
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

from benchmarks import v1_adapter
from benchmarks.v1_adapter import REPO_ROOT, V1Diagnostics, V1EngineClassifier, build_case, close_case, mirror_delivery

BACKEND = Path(__file__).resolve().parents[1]
RESULTS = BACKEND / "benchmarks" / "results"
FORBIDDEN_OUT = (REPO_ROOT / "evals" / "results").resolve()
ENGINES = ["baseline", "lookup", "offline", "claude_v1_replay"]
LABELS = {"claude_v1_replay": "v1 parity (replayed v1 recordings, not a v2 measurement)"}
SPLITS = ("all", "dev", "heldout")
RATE_KEYS = ("accuracy", "auto_approve_rate", "auto_approved_precision", "escalation_rate", "rag_hit_at_3")


def load_cases() -> list[dict[str, Any]]:
    lines = (REPO_ROOT / "evals" / "cases.jsonl").read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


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


async def run_one(
    case: dict[str, Any], engine: str, run: int, *, sm: Any, embedder: Any, workspace_id: uuid.UUID, tag: str
) -> dict[str, Any]:
    from langgraph.checkpoint.memory import InMemorySaver

    from p4desk.agent.graph import GraphDeps, build_graph
    from p4desk.db.models import Provider
    from p4desk.db.repositories import insert_delivery

    app, incident, case_text = await build_case(case)
    try:
        mirror = mirror_delivery(app, incident)
        async with sm() as s:
            d = await insert_delivery(
                s,
                workspace_id=workspace_id,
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
        classifier = V1EngineClassifier(engine, app, incident, case_text, run)
        deps = GraphDeps(
            sessionmaker=sm, embedder=embedder, diagnostics=V1Diagnostics(), classifier=classifier, redis=NullRedis()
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
    diag = classifier.diagnosis
    error = diag.error if diag is not None else "classifier did not run"
    label = case["label"]
    citations = values.get("citations") or []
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


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--engines", default="baseline,lookup,offline")
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--embedder", choices=["fastembed", "fake"], default="fastembed")
    p.add_argument("--limit", type=int, default=None, help="first N cases (file order)")
    p.add_argument("--split", choices=["all", "dev", "heldout"], default="all")
    p.add_argument("--out", default=None, help="default: backend/benchmarks/results/<date>-<engines>.json")
    p.add_argument("--database-url", default=None, help="migrated Postgres (default: DATABASE_URL or settings)")
    args = p.parse_args(argv)
    engines = [e.strip() for e in args.engines.split(",") if e.strip()]
    unknown = [e for e in engines if e not in ENGINES]
    if unknown or not engines:
        p.error(f"unknown engines {unknown}; choose from {ENGINES}")
    args.engine_list = engines
    if args.runs < 1:
        p.error("--runs must be >= 1")
    if args.embedder == "fake" and args.database_url is None and not is_scratch_database(default_database_url()):
        p.error(
            "--embedder fake re-ingests the runbooks with hash vectors: pass --database-url explicitly "
            "(or use a default DATABASE_URL whose database name contains 'test' or 'bench')"
        )
    if args.out is None:
        args.out = str(RESULTS / f"{datetime.now(UTC):%Y-%m-%d}-{'-'.join(engines)}.json")
    out = Path(args.out).resolve()
    if out == FORBIDDEN_OUT or FORBIDDEN_OUT in out.parents:
        p.error("never write under evals/results/ (v1's frozen results)")
    return args


def is_scratch_database(url: str) -> bool:
    from sqlalchemy.engine import make_url

    name = (make_url(url).database or "").lower()
    return "test" in name or "bench" in name


def default_database_url() -> str:
    """DATABASE_URL from the environment, else the settings default. The repo .env is never read here."""
    from p4desk.core.config import Settings

    return os.environ.get("DATABASE_URL") or str(Settings.model_fields["database_url"].default)


async def main_async(argv: list[str] | None = None) -> int:
    from cryptography.fernet import Fernet

    from p4desk.db.repositories import create_workspace
    from p4desk.db.session import make_engine, make_sessionmaker
    from p4desk.rag.doc_ingestor import ingest_dir
    from p4desk.rag.embedder import FakeEmbedder, FastEmbedder

    args = parse_args(argv)
    cases = load_cases()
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
    try:
        async with sm() as s:
            chunks = await ingest_dir(s, embedder, BACKEND / "runbooks")
            ws = await create_workspace(s, f"benchmark-{tag}", {}, Fernet.generate_key().decode())
            workspace_id = ws.id
            await s.commit()
        total = len(args.engine_list) * args.runs * len(cases)
        for eng in args.engine_list:
            for run in range(1, args.runs + 1):
                for case in cases:
                    rows.append(
                        await run_one(case, eng, run, sm=sm, embedder=embedder, workspace_id=workspace_id, tag=tag)
                    )
                    if len(rows) % 50 == 0:
                        print(f"... {len(rows)}/{total} ({time.perf_counter() - started:.0f} s)", flush=True)
    finally:
        await engine.dispose()
    wall = round(time.perf_counter() - started, 1)
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "what": "v1's frozen benchmark cases run through the v2 triage graph (DESIGN §8); stops at the gate",
        "engines": args.engine_list,
        "labels": {e: LABELS[e] for e in args.engine_list if e in LABELS},
        "runs": args.runs,
        "embedder": args.embedder,
        "limit": args.limit,
        "split_filter": args.split,
        "dataset": {s: sum(1 for c in cases if s == "all" or c["split"] == s) for s in SPLITS},
        "runbook_chunks": chunks,
        "confidence_threshold": 0.80,
        "mirror_rule": (v1_adapter.__doc__ or "").strip(),
        "wall_clock_s": wall,
        "metrics": build_metrics(rows, args.engine_list, args.runs),
        "rows": rows,
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    print(markdown_table(report))
    print(f"\n{len(rows)} graph runs in {wall} s; wrote {out}")
    return 0


def main() -> int:
    # R19: no paid calls. The key is removed before anything can read it; v1 replays cassettes only.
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
