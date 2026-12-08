"""Time real stdio MCP diagnostic tool calls, exactly as the worker makes them (`DiagnosticsClient.call`).

`DiagnosticsClient` keeps one long-lived child process + MCP session per server (DECISIONS #61), so two figures
are reported per server:

- first_call: a fresh client's first call (spawn the child, import, MCP initialize, one tool call), one fresh
  client per sample, each closed (untimed) afterwards. This is what every call cost before DECISIONS #61, and
  what a worker pays once per server after it starts or after a child dies.
- subsequent: the same client's later calls on its open session (after --warmup calls), the steady state.

For comparison the same call is also timed in-process (`InProcessDiagnostics`, what tests and the benchmark use),
so the difference is the stdio/process overhead.

- provider_inspector: reads one delivery row this script inserts (and deletes afterwards) in the database given
  by --database-url (default: env DATABASE_URL). Use a test database.
- net_probe: probes http://127.0.0.1/, which the SSRF guard refuses before any connect, so the figure is spawn +
  protocol + guard only, with no network time. A real probe adds DNS, TCP and TLS on top.

Every timed call must return a real result (not `tool_error`), or the script fails: timing failures would be
meaningless.

    uv run python scripts/measure_mcp_latency.py --database-url postgresql+asyncpg://... [--n 20] [--json out.json]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import platform
import statistics
import sys
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from cryptography.fernet import Fernet

from p4desk.agent.mcp_client import Diagnostics, DiagnosticsClient, InProcessDiagnostics
from p4desk.db.models import Provider, WebhookDelivery, Workspace
from p4desk.db.repositories import create_workspace, insert_delivery
from p4desk.db.session import make_engine, make_sessionmaker

PROBE_URL = "http://127.0.0.1/"


def _pct(ms: list[float], q: float) -> float:
    s = sorted(ms)
    return s[max(math.ceil(q * len(s)) - 1, 0)]


def _stats(ms: list[float]) -> dict[str, float]:
    return {
        "n": len(ms),
        "p50_ms": round(statistics.median(ms), 1),
        "p95_ms": round(_pct(ms, 0.95), 1),
        "min_ms": round(min(ms), 1),
        "max_ms": round(max(ms), 1),
    }


def _check(server: str, out: dict[str, Any]) -> None:
    if server == "net_probe":
        ok = out.get("blocked") is True
    else:
        ok = out.get("provider") == "github" and "error" not in out
    if not ok:
        raise SystemExit(f"{server} returned no real result, refusing to time it: {out}")


async def _time(diag: Diagnostics, server: Any, tool: str, args: dict[str, Any], n: int, warmup: int) -> list[float]:
    for _ in range(warmup):
        _check(server, await diag.call(server, tool, args))
    out: list[float] = []
    for _ in range(n):
        t = time.perf_counter()
        result = await diag.call(server, tool, args)
        out.append((time.perf_counter() - t) * 1000)
        _check(server, result)
    return out


async def _time_first_calls(
    make: Callable[[], DiagnosticsClient], server: Any, tool: str, args: dict[str, Any], n: int
) -> list[float]:
    out: list[float] = []
    for _ in range(n):
        client = make()
        try:
            t = time.perf_counter()
            result = await client.call(server, tool, args)
            out.append((time.perf_counter() - t) * 1000)
        finally:
            await client.aclose()  # untimed: the child's exit is not part of a call
        _check(server, result)
    return out


async def main(database_url: str, n: int, warmup: int) -> dict[str, Any]:
    engine = make_engine(database_url)
    sm = make_sessionmaker(engine)
    async with sm() as s:
        ws = await create_workspace(s, f"mcp-latency-{uuid.uuid4().hex[:6]}", {}, Fernet.generate_key().decode())
        d = await insert_delivery(
            s,
            workspace_id=ws.id,
            provider=Provider.github,
            external_delivery_id=f"mcp-latency-{uuid.uuid4().hex}",
            signature_valid=True,
            signature_reason="ok",
            headers={"retry-after": "30", "x-github-event": "issues"},
            payload={"id": "x"},
            http_status=202,
        )
        assert d is not None
        await s.commit()
        ws_id, did = ws.id, str(d.id)
    results: dict[str, Any] = {}
    try:

        def make() -> DiagnosticsClient:
            return DiagnosticsClient(python=sys.executable, database_url=database_url)

        inproc = InProcessDiagnostics(sm)
        calls = [
            ("provider_inspector", "inspect_delivery", {"delivery_id": did}),
            ("net_probe", "probe_endpoint", {"url": PROBE_URL}),
        ]
        for server, tool, args in calls:
            first = await _time_first_calls(make, server, tool, args, n)
            stdio = make()
            try:
                subsequent = await _time(stdio, server, tool, args, n, max(warmup, 1))  # >= 1: the open is untimed
            finally:
                await stdio.aclose()
            results[server] = {
                "stdio_first_call": _stats(first),
                "stdio_subsequent": _stats(subsequent),
                "in_process": _stats(await _time(inproc, server, tool, args, n, warmup)),
            }
    finally:
        async with sm() as s:
            await s.execute(WebhookDelivery.__table__.delete().where(WebhookDelivery.workspace_id == ws_id))
            await s.execute(Workspace.__table__.delete().where(Workspace.id == ws_id))
            await s.commit()
        await engine.dispose()
    return {
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "host": f"{platform.system()} {platform.release()} {platform.machine()}, Python {platform.python_version()}",
        "event_loop": type(asyncio.get_running_loop()).__name__,
        "warmup_calls_per_server": warmup,
        "mode": "persistent session: first call (fresh client each) vs subsequent calls (one open session)",
        "servers": results,
    }


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--database-url", default=os.environ.get("DATABASE_URL"))
    ap.add_argument("--n", type=int, default=20)
    ap.add_argument("--warmup", type=int, default=1)
    ap.add_argument("--json", help="also write the result to this file")
    a = ap.parse_args()
    if not a.database_url:
        raise SystemExit("--database-url or DATABASE_URL is required (a test database)")
    if a.n < 1:
        raise SystemExit("--n must be >= 1")
    out = asyncio.run(main(a.database_url, a.n, a.warmup))
    text = json.dumps(out, indent=2)
    print(text)
    if a.json:
        with open(a.json, "w", encoding="utf-8") as f:
            f.write(text + "\n")
