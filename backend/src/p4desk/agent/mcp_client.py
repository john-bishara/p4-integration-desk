"""How the agent reaches the read-only MCP diagnostic servers.

`DiagnosticsClient` speaks real MCP over stdio (one long-lived child process + session per server, opened on first
use, start-up shared by concurrent callers, one overall deadline per call). `InProcessDiagnostics` calls the
same core functions directly, for tests and the benchmark. Both satisfy `Diagnostics`.
"""

from __future__ import annotations

import asyncio
import functools
import json
import sys
from collections.abc import Awaitable, Callable
from typing import Any, Literal, Protocol, TypeVar

import anyio
from mcp import ClientSession, MCPError, StdioServerParameters, stdio_client
from mcp.types import CONNECTION_CLOSED, REQUEST_TIMEOUT, CallToolResult, TextContent
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.mcp_servers import net_probe_server, provider_inspector_server

ServerName = Literal["net_probe", "provider_inspector"]
MODULES: dict[str, str] = {
    "net_probe": "p4desk.mcp_servers.net_probe_server",
    "provider_inspector": "p4desk.mcp_servers.provider_inspector_server",
}
TOOLS: dict[str, str] = {"net_probe": "probe_endpoint", "provider_inspector": "inspect_delivery"}
T = TypeVar("T")


class Diagnostics(Protocol):
    async def call(self, server: ServerName, tool: str, args: dict[str, Any]) -> dict[str, Any]: ...


def _check(server: str, tool: str) -> None:
    if TOOLS.get(server) != tool:
        raise ValueError(f"unknown tool {server}.{tool}")


def tool_error(error_type: str) -> dict[str, Any]:
    """The one error shape both clients return. Tool/exception text is never echoed (it could leak)."""
    return {"error": "tool_error", "error_type": error_type}


def unwrap_result(result: CallToolResult) -> dict[str, Any]:
    """Structured content of a dict-returning tool; anything else becomes tool_error()."""
    if not isinstance(result, CallToolResult):
        return tool_error(type(result).__name__)
    if result.is_error:
        return tool_error("ToolError")
    data: Any = result.structured_content
    if not isinstance(data, dict):
        text = "".join(c.text for c in result.content if isinstance(c, TextContent))
        try:
            data = json.loads(text)
        except ValueError:
            return tool_error("NonJsonResult")
    return data if isinstance(data, dict) else tool_error("NonObjectResult")


class _StdioSession:
    """One stdio child process plus its initialized `ClientSession`, owned by a dedicated task.

    `stdio_client` and `ClientSession` are anyio task groups: they must be entered and exited in the same task, so
    a job's task cannot open the session and `on_shutdown` close it. The owner task opens both, publishes the
    session, and parks until `stop()` cancels its anyio scope. An anyio scope, not `Task.cancel()`: the SDK shields
    its process shutdown (close stdin, wait, kill the tree) against anyio cancellation, which a native cancel can
    defeat. Callers use the session from their own tasks: the SDK correlates requests by id, so one session
    carries concurrent calls.

    Start-up is bounded on the session itself (`startup_timeout_s`), not by any one caller, so every caller waiting
    for the same start-up shares it and one caller's deadline never kills it for the others.
    """

    def __init__(self, params: StdioServerParameters, startup_timeout_s: float) -> None:
        self._params = params
        self._startup_timeout_s = startup_timeout_s
        self._scope = anyio.CancelScope()  # cancelled before it is entered still cancels on entry
        self._ready = asyncio.Event()
        self.session: ClientSession | None = None
        self.task: asyncio.Task[None] | None = None
        self.stopped = False
        self.startup_timed_out = False

    def start(self) -> None:
        self.task = asyncio.create_task(self._run(), name="mcp-stdio-session")
        asyncio.get_running_loop().call_later(self._startup_timeout_s, self._startup_watchdog)

    def _startup_watchdog(self) -> None:
        if not self._ready.is_set():  # spawn + import + initialize took too long: a hung child is a tool_error
            self.startup_timed_out = True
            self.stop()
            self._ready.set()  # waiters fail (and may retry) now; the child is killed in the background

    async def _run(self) -> None:
        try:
            with self._scope:
                async with stdio_client(self._params) as (read, write), ClientSession(read, write) as session:
                    await session.initialize()
                    self.session = session
                    self._ready.set()
                    await anyio.sleep_forever()
        finally:
            self.session = None
            self._ready.set()  # wakes every opener whose child died (or was stopped) before initialize finished

    async def wait_ready(self) -> ClientSession:
        await self._ready.wait()
        if self.session is None:
            if self.startup_timed_out:
                raise TimeoutError("MCP server start-up timed out")
            assert self.task is not None
            await asyncio.wait({self.task})  # finished (the finally above ran); surface why
            exc = None if self.task.cancelled() else self.task.exception()
            raise exc if exc is not None else ConnectionError("MCP session closed during start-up")
        return self.session

    def stop(self) -> None:
        self.stopped = True
        self._scope.cancel()


def _retryable(exc: BaseException) -> bool:
    """A dead or stuck child: spawn failure, start-up/read timeout, closed connection (incl. inside a group)."""
    if isinstance(exc, BaseExceptionGroup):
        return any(_retryable(e) for e in exc.exceptions)
    if isinstance(exc, MCPError):
        return exc.code in (CONNECTION_CLOSED, REQUEST_TIMEOUT)
    return isinstance(exc, TimeoutError | OSError | anyio.ClosedResourceError | anyio.BrokenResourceError)


class DiagnosticsClient:
    """Real MCP over stdio: one long-lived child process + session per server, opened on first use.

    - Concurrent calls share the session, and also its start-up: the session being opened is published at once,
      so callers that arrive meanwhile wait for that one start-up instead of each spawning their own.
    - A call that finds its child dead or stuck (spawn failure, start-up or read timeout, closed connection)
      discards that session and is retried once on a fresh one (shared the same way).
    - Every call has ONE overall deadline (`deadline_s`, default `MCP_CALL_DEADLINE_S` = 30 s) covering the wait
      for a start-up, the start-up, the call and the retry; past it the call is a `TimeoutError` tool_error, and a
      child stuck in that call is discarded. `timeout_s` (20 s) still bounds one start-up and one request.
    - `aclose()` stops every child; call it at process shutdown.
    """

    def __init__(
        self,
        python: str = sys.executable,
        database_url: str | None = None,
        timeout_s: float = 20.0,
        deadline_s: float | None = None,
        *,
        inspector_enabled: bool = True,
        net_probe_allowed_ports: str | None = None,
    ) -> None:
        if deadline_s is None:
            from p4desk.core import ops_settings

            deadline_s = ops_settings.mcp_call_deadline_s()
        self._python = python
        self._database_url = database_url
        self._inspector_enabled = inspector_enabled
        self._net_probe_ports = net_probe_allowed_ports
        self._timeout_s = timeout_s
        self._deadline_s: float | None = deadline_s if deadline_s > 0 else None  # 0: no overall deadline
        self._current: dict[str, _StdioSession] = {}
        self._owned: set[_StdioSession] = set()  # every session whose owner task has not finished yet
        self._closed = False

    def _params(self, server: ServerName) -> StdioServerParameters:
        """The child env is mcp's allow-list plus exactly the values passed here (never the app's .env)."""
        env = None
        if server == "provider_inspector":
            if not self._inspector_enabled:  # every path (call, list_tools, warm-up) ends here: never the RW role
                raise RuntimeError("provider_inspector is disabled: no INSPECTOR_DATABASE_URL (L-6)")
            from p4desk.core.config import get_settings

            env = {"DATABASE_URL": self._database_url or get_settings().database_url}
        elif self._net_probe_ports is not None:
            env = {net_probe_server.ALLOWED_PORTS_ENV: self._net_probe_ports}
        return StdioServerParameters(command=self._python, args=["-m", MODULES[server]], env=env)

    def _holder(self, server: ServerName) -> _StdioSession:
        """The current session (ready or still starting), else a new one, published before any await so that
        concurrent callers share it."""
        if self._closed:
            raise RuntimeError("DiagnosticsClient is closed")
        current = self._current.get(server)
        if current is not None and not current.stopped:
            return current
        holder = _StdioSession(self._params(server), self._timeout_s)
        self._owned.add(holder)
        holder.start()
        assert holder.task is not None
        holder.task.add_done_callback(functools.partial(self._forget, server, holder))
        self._current[server] = holder
        return holder

    def _forget(self, server: ServerName, holder: _StdioSession, _task: asyncio.Task[None]) -> None:
        self._owned.discard(holder)
        if self._current.get(server) is holder:  # died on its own: the next call opens a fresh one
            del self._current[server]

    def _discard(self, server: ServerName, holder: _StdioSession) -> None:
        """Stop a session in the background; only the current one is unpublished (a concurrent caller's failure
        must not kill the replacement another caller just opened)."""
        if self._current.get(server) is holder:
            del self._current[server]
        holder.stop()

    async def _attempt(self, server: ServerName, call: Callable[[ClientSession, float], Awaitable[T]]) -> T:
        loop = asyncio.get_running_loop()
        deadline = None if self._deadline_s is None else loop.time() + self._deadline_s
        calling: _StdioSession | None = None  # the session a request is in flight on, if any
        try:
            async with asyncio.timeout_at(deadline):
                for attempt in (1, 2):
                    holder: _StdioSession | None = None
                    try:
                        holder = self._holder(server)
                        session = await holder.wait_ready()
                        budget = self._timeout_s if deadline is None else min(self._timeout_s, deadline - loop.time())
                        calling = holder  # not reset on cancellation: the deadline handler below needs it
                        try:
                            result = await call(session, max(budget, 0.001))
                        except MCPError as exc:
                            if exc.code == REQUEST_TIMEOUT:  # same error_type as a start-up timeout
                                raise TimeoutError(f"{server} call timed out") from exc
                            raise
                        calling = None
                        return result
                    except Exception as exc:
                        calling = None
                        if holder is not None and _retryable(exc):
                            self._discard(server, holder)
                        if not _retryable(exc) or attempt == 2 or self._closed:
                            raise
        except TimeoutError:
            if calling is not None:  # the overall deadline hit mid-request: that child is stuck
                self._discard(server, calling)
            raise
        raise AssertionError("unreachable")

    async def list_tools(self, server: ServerName) -> list[str]:
        async def run(session: ClientSession, _budget: float) -> list[str]:
            return [t.name for t in (await session.list_tools()).tools]

        return await self._attempt(server, run)

    async def call(self, server: ServerName, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        _check(server, tool)  # an unknown tool is a programming error: raised by both clients
        if server == "provider_inspector" and not self._inspector_enabled:
            return tool_error("InspectorNotConfigured")  # no read-only URL in production (L-6): never the RW role

        async def run(session: ClientSession, budget: float) -> CallToolResult:
            result = await session.call_tool(tool, args, read_timeout_seconds=budget)
            assert isinstance(result, CallToolResult)  # default call_tool flags refuse the other result shapes
            return result

        try:
            return unwrap_result(await self._attempt(server, run))
        except Exception as exc:  # spawn/transport/protocol failure: same shape as InProcessDiagnostics
            return tool_error(type(exc).__name__)

    async def aclose(self) -> None:
        """Stop every child and wait for each to exit (the SDK closes stdin, waits 2 s, then kills the tree)."""
        self._closed = True
        self._current.clear()
        holders = list(self._owned)
        for holder in holders:
            holder.stop()
        await asyncio.gather(*(h.task for h in holders if h.task is not None), return_exceptions=True)


async def aclose_diagnostics(diagnostics: object) -> None:
    """Close a `Diagnostics` that owns child processes (`DiagnosticsClient`); a no-op for the others."""
    close = getattr(diagnostics, "aclose", None)
    if close is not None:
        await close()


class InProcessDiagnostics:
    def __init__(
        self,
        sessionmaker: async_sessionmaker[AsyncSession] | None,
        resolver: net_probe_server.Resolver | None = None,
        connector: net_probe_server.Connector | None = None,
    ) -> None:
        self._sessionmaker = sessionmaker
        self._resolver = resolver or net_probe_server.default_resolver
        self._connector = connector

    async def call(self, server: ServerName, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        _check(server, tool)  # an unknown tool is a programming error: raised by both clients
        try:
            return await self._call(server, args)
        except Exception as exc:
            return tool_error(type(exc).__name__)

    async def _call(self, server: ServerName, args: dict[str, Any]) -> dict[str, Any]:
        if server == "net_probe":
            return await net_probe_server.probe(str(args.get("url", "")), self._resolver, self._connector)
        did = provider_inspector_server.parse_delivery_id(args.get("delivery_id"))
        if did is None:
            return {"error": "invalid_delivery_id"}
        if self._sessionmaker is None:
            raise RuntimeError("InProcessDiagnostics needs a sessionmaker for provider_inspector")
        async with self._sessionmaker() as session:
            return await provider_inspector_server.inspect(session, did)
