"""DiagnosticsClient keeps one long-lived stdio MCP session per server (DECISIONS #61, DESIGN §20).

Lifecycle tests run a small fixture server (`fixtures/fake_mcp_server.py`) through the real `_params` (so the
real environment allow-list applies) with only the script swapped in. A tool result carries the child's pid, so
"one child for N calls" and "a fresh child after a failure" are checked directly, and liveness is checked
without signalling the process (on Windows `os.kill(pid, 0)` would terminate it).
"""

from __future__ import annotations

import asyncio
import ctypes
import os
import sys
import time
from pathlib import Path
from typing import Any, Literal

import pytest
from mcp import StdioServerParameters

from p4desk.agent.mcp_client import DiagnosticsClient, aclose_diagnostics

FAKE = str(Path(__file__).parent / "fixtures" / "fake_mcp_server.py")
PROBE: tuple[Literal["net_probe"], str] = ("net_probe", "probe_endpoint")


def _alive(pid: int) -> bool:
    if sys.platform == "win32":
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined,unused-ignore]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            kernel32.GetExitCodeProcess(handle, ctypes.byref(code))
            return code.value == 259  # STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)  # POSIX only: signal 0 is an existence check
    except ProcessLookupError:
        return False
    return True


async def _gone(pid: int, within_s: float = 10.0) -> bool:
    deadline = time.monotonic() + within_s
    while _alive(pid):
        if time.monotonic() > deadline:
            return False
        await asyncio.sleep(0.05)
    return True


def _fake(client: DiagnosticsClient, spawns: list[str] | None = None) -> DiagnosticsClient:
    """Keep the real params (command, env allow-list) and swap only the server module for the fixture script."""
    real = client._params

    def params(server: Any) -> StdioServerParameters:
        if spawns is not None:
            spawns.append(server)
        return real(server).model_copy(update={"args": [FAKE]})

    client._params = params  # type: ignore[method-assign]
    return client


async def test_one_child_serves_many_calls() -> None:
    spawns: list[str] = []
    client = _fake(DiagnosticsClient(), spawns)
    try:
        outs = [await client.call(*PROBE, {"url": f"https://x{i}.example/"}) for i in range(5)]
        assert [o["url"] for o in outs] == [f"https://x{i}.example/" for i in range(5)]
        assert len({o["pid"] for o in outs}) == 1
        assert spawns == ["net_probe"]
    finally:
        await client.aclose()


async def test_concurrent_first_calls_spawn_one_child_and_share_it() -> None:
    spawns: list[str] = []
    client = _fake(DiagnosticsClient(), spawns)
    try:
        outs = await asyncio.gather(*(client.call(*PROBE, {"url": str(i)}) for i in range(6)))
        assert len({o["pid"] for o in outs}) == 1 and spawns == ["net_probe"]

        async def timed(args: dict[str, Any]) -> float:
            await client.call(*PROBE, args)
            return time.perf_counter()

        slow, fast = await asyncio.gather(timed({"sleep": 1.0}), timed({}))
        assert fast < slow  # the session multiplexes: a fast call is not queued behind a slow one
        assert spawns == ["net_probe"]
    finally:
        await client.aclose()


async def test_each_server_gets_its_own_child() -> None:
    client = _fake(DiagnosticsClient(database_url="postgresql+asyncpg://u:p@db.example/x"))
    try:
        probe = await client.call(*PROBE, {})
        inspect = await client.call("provider_inspector", "inspect_delivery", {"delivery_id": "d"})
        assert probe["pid"] != inspect["pid"]
    finally:
        await client.aclose()


async def test_killed_child_is_replaced_on_the_next_call() -> None:
    client = _fake(DiagnosticsClient())
    try:
        first = (await client.call(*PROBE, {}))["pid"]
        os.kill(first, 9)  # a pid we spawned and just read back; SIGKILL / TerminateProcess
        assert await _gone(first)
        out = await client.call(*PROBE, {"url": "after"})
        assert out["url"] == "after" and out["pid"] != first
        assert (await client.call(*PROBE, {}))["pid"] == out["pid"]  # the replacement is kept
    finally:
        await client.aclose()


async def test_child_dying_mid_call_is_retried_once_on_a_fresh_child(tmp_path: Path) -> None:
    client = _fake(DiagnosticsClient())
    try:
        out = await client.call(*PROBE, {"die_once": str(tmp_path / "died")})
        died = int((tmp_path / "died").read_text())
        assert "error_type" not in out and out["pid"] != died
        assert not _alive(died)
    finally:
        await client.aclose()


async def test_call_timeout_discards_the_stuck_child_and_retries(tmp_path: Path) -> None:
    client = _fake(DiagnosticsClient(timeout_s=3.0))
    try:
        await client.call(*PROBE, {})  # warm: the 3 s budget below is the call, not the start-up
        started = time.perf_counter()
        out = await client.call(*PROBE, {"hang_once": str(tmp_path / "hung")})
        stuck = int((tmp_path / "hung").read_text())
        assert "error_type" not in out and out["pid"] != stuck
        assert time.perf_counter() - started < 15
        assert await _gone(stuck)  # discarded: stdin closed, 2 s grace, then the tree is killed
    finally:
        await client.aclose()


async def test_call_that_times_out_twice_is_a_timeout_tool_error() -> None:
    client = _fake(DiagnosticsClient(timeout_s=3.0))
    try:
        await client.call(*PROBE, {})
        started = time.perf_counter()
        out = await client.call(*PROBE, {"hang": True})
        assert out == {"error": "tool_error", "error_type": "TimeoutError"}
        assert time.perf_counter() - started < 20
        assert "pid" in await client.call(*PROBE, {})  # the next call gets a working child again
    finally:
        await client.aclose()


async def test_aclose_stops_every_child_and_refuses_new_calls() -> None:
    client = _fake(DiagnosticsClient(database_url="postgresql+asyncpg://u:p@db.example/x"))
    pids = [
        (await client.call(*PROBE, {}))["pid"],
        (await client.call("provider_inspector", "inspect_delivery", {"delivery_id": "d"}))["pid"],
    ]
    assert all(_alive(p) for p in pids)
    await client.aclose()
    assert all(not _alive(p) for p in pids)  # aclose waits for each child to exit
    assert await client.call(*PROBE, {}) == {"error": "tool_error", "error_type": "RuntimeError"}
    await aclose_diagnostics(client)  # idempotent


async def test_aclose_also_stops_a_child_that_is_still_starting() -> None:
    client = DiagnosticsClient(timeout_s=30.0)
    hang = StdioServerParameters(command=sys.executable, args=["-c", "import time; time.sleep(60)"])
    client._params = lambda server: hang  # type: ignore[method-assign]
    call = asyncio.create_task(client.call(*PROBE, {}))
    await asyncio.sleep(1.0)
    started = time.perf_counter()
    await client.aclose()
    assert time.perf_counter() - started < 10
    assert (await call)["error"] == "tool_error"
    assert not client._owned


async def test_environment_allow_list_holds_for_the_long_lived_children(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("FERNET_KEY", "ANTHROPIC_API_KEY", "JWT_SECRET", "P4_CANARY_SECRET"):
        monkeypatch.setenv(key, "should-not-leak")
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@parent.example/should-not-leak")
    client = _fake(DiagnosticsClient(database_url="postgresql+asyncpg://u:p@db.example/x"))
    try:
        for _ in range(2):  # the first call and a reused-session call see the same child environment
            probe_env = set((await client.call(*PROBE, {}))["env"])
            inspector_env = set(
                (await client.call("provider_inspector", "inspect_delivery", {"delivery_id": "d"}))["env"]
            )
            from mcp.client.stdio import DEFAULT_INHERITED_ENV_VARS

            # Set by the child interpreter itself, not inherited and never a secret: the Windows venv launcher shim, and
            # LC_CTYPE from Python's C-locale coercion (PEP 538) on POSIX hosts whose locale is C/POSIX.
            allowed = {k.upper() for k in DEFAULT_INHERITED_ENV_VARS} | {"__PYVENV_LAUNCHER__", "LC_CTYPE"}
            assert {k.upper() for k in probe_env} <= allowed, probe_env
            assert {k.upper() for k in inspector_env} <= allowed | {"DATABASE_URL"}, inspector_env
            assert "DATABASE_URL" in inspector_env and "DATABASE_URL" not in probe_env
    finally:
        await client.aclose()


async def test_worker_shutdown_closes_the_diagnostics_children(monkeypatch: pytest.MonkeyPatch) -> None:
    from p4desk.core.config import Settings
    from p4desk.worker import arq_worker

    settings = Settings(_env_file=None, llm_mode="off", anthropic_api_key=None, embedder="fake")  # type: ignore[call-arg]
    monkeypatch.setattr(arq_worker, "get_settings", lambda: settings)
    real = DiagnosticsClient._params
    monkeypatch.setattr(
        DiagnosticsClient, "_params", lambda self, server: real(self, server).model_copy(update={"args": [FAKE]})
    )
    ctx: dict[str, Any] = {"redis": object()}
    await arq_worker.on_startup(ctx)
    try:
        diagnostics = ctx["run_triage"].__self__.deps.diagnostics
        assert ctx["diagnostics"] is diagnostics
        pid = (await diagnostics.call(*PROBE, {}))["pid"]
        assert _alive(pid)
    finally:
        await arq_worker.on_shutdown(ctx)
    assert not _alive(pid)


# ---------- one overall deadline per call; concurrent callers share one start-up (final review finding 2) ----------

HANG_AT_START = StdioServerParameters(command=sys.executable, args=["-c", "import time; time.sleep(60)"])


def _hanging(client: DiagnosticsClient, spawns: list[str]) -> DiagnosticsClient:
    def params(server: Any) -> StdioServerParameters:
        spawns.append(server)
        return HANG_AT_START

    client._params = params  # type: ignore[method-assign]
    return client


async def _timed_calls(client: DiagnosticsClient, n: int) -> tuple[list[dict[str, Any]], list[float]]:
    started = time.perf_counter()

    async def one(i: int) -> tuple[dict[str, Any], float]:
        out = await client.call(*PROBE, {"url": str(i)})
        return out, time.perf_counter() - started

    done = await asyncio.gather(*(one(i) for i in range(n)))
    return [o for o, _ in done], [t for _, t in done]


async def test_concurrent_calls_with_a_hung_start_up_all_end_by_the_deadline() -> None:
    """5 deliveries hit a server whose child hangs at start-up. The start-up bound alone (20 s) would hold them
    far longer; the overall deadline ends every call by ~2 s, and they waited for ONE shared start-up."""
    spawns: list[str] = []
    client = _hanging(DiagnosticsClient(timeout_s=20.0, deadline_s=2.0), spawns)
    try:
        outs, ends = await _timed_calls(client, 5)
        assert outs == [{"error": "tool_error", "error_type": "TimeoutError"}] * 5
        assert max(ends) < 4.0, ends  # deadline 2 s plus scheduling slack; the convoy took (N+1+k) x timeout
        assert spawns == ["net_probe"]
    finally:
        await client.aclose()


async def test_concurrent_waiters_share_the_start_up_and_its_retry() -> None:
    """Start-up times out at 1 s: all 5 callers retry together on ONE fresh child, so all finish at ~2 s (before:
    6 / 7 / 8 / 9 / 10 s, each waiter running its own start-up behind the open lock)."""
    spawns: list[str] = []
    client = _hanging(DiagnosticsClient(timeout_s=1.0, deadline_s=30.0), spawns)
    try:
        outs, ends = await _timed_calls(client, 5)
        assert outs == [{"error": "tool_error", "error_type": "TimeoutError"}] * 5
        assert max(ends) < 4.5, ends
        assert spawns == ["net_probe", "net_probe"]  # the first start-up and the shared retry
    finally:
        await client.aclose()


async def test_deadline_mid_call_discards_the_stuck_child() -> None:
    client = _fake(DiagnosticsClient(timeout_s=20.0, deadline_s=8.0))
    try:
        stuck = (await client.call(*PROBE, {}))["pid"]  # warm (start-up ~2 s, outside the next call's deadline)
        started = time.perf_counter()
        out = await client.call(*PROBE, {"hang": True})  # the 20 s read timeout would hold it far longer
        assert out == {"error": "tool_error", "error_type": "TimeoutError"}
        assert time.perf_counter() - started < 10
        assert await _gone(stuck)
        assert (await client.call(*PROBE, {}))["pid"] != stuck  # the next call gets a fresh child
    finally:
        await client.aclose()


def test_default_deadline_comes_from_ops_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MCP_CALL_DEADLINE_S", "12")
    assert DiagnosticsClient()._deadline_s == 12.0
    monkeypatch.setenv("MCP_CALL_DEADLINE_S", "0")
    assert DiagnosticsClient()._deadline_s is None  # 0 switches the overall deadline off
