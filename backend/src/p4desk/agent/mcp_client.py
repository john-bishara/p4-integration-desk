"""How the agent reaches the read-only MCP diagnostic servers.

`DiagnosticsClient` speaks real MCP over stdio (one subprocess + session per call). `InProcessDiagnostics`
calls the same core functions directly, for tests and the benchmark. Both satisfy `Diagnostics`.
"""

from __future__ import annotations

import json
import sys
from typing import Any, Literal, Protocol

from mcp import ClientSession, StdioServerParameters, stdio_client
from mcp.types import CallToolResult, TextContent
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from p4desk.mcp_servers import net_probe_server, provider_inspector_server

ServerName = Literal["net_probe", "provider_inspector"]
MODULES: dict[str, str] = {
    "net_probe": "p4desk.mcp_servers.net_probe_server",
    "provider_inspector": "p4desk.mcp_servers.provider_inspector_server",
}
TOOLS: dict[str, str] = {"net_probe": "probe_endpoint", "provider_inspector": "inspect_delivery"}


class Diagnostics(Protocol):
    async def call(self, server: ServerName, tool: str, args: dict[str, Any]) -> dict[str, Any]: ...


def _check(server: str, tool: str) -> None:
    if TOOLS.get(server) != tool:
        raise ValueError(f"unknown tool {server}.{tool}")


def unwrap_result(result: CallToolResult) -> dict[str, Any]:
    """Structured content of a dict-returning tool; tool errors become {"error": ...}."""
    text = "".join(c.text for c in result.content if isinstance(c, TextContent))
    if result.is_error:
        return {"error": f"tool_error: {text[:200]}"}
    data: Any = result.structured_content
    if not isinstance(data, dict):
        try:
            data = json.loads(text)
        except ValueError:
            return {"error": "non_json_tool_result"}
    return data if isinstance(data, dict) else {"error": "non_object_tool_result"}


class DiagnosticsClient:
    def __init__(self, python: str = sys.executable, database_url: str | None = None, timeout_s: float = 20.0) -> None:
        self._python = python
        self._env = {"DATABASE_URL": database_url} if database_url else None  # child env is allow-listed
        self._timeout_s = timeout_s

    def _params(self, server: ServerName) -> StdioServerParameters:
        return StdioServerParameters(command=self._python, args=["-m", MODULES[server]], env=self._env)

    async def list_tools(self, server: ServerName) -> list[str]:
        async with stdio_client(self._params(server)) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            return [t.name for t in (await session.list_tools()).tools]

    async def call(self, server: ServerName, tool: str, args: dict[str, Any]) -> dict[str, Any]:
        _check(server, tool)
        async with stdio_client(self._params(server)) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            result = await session.call_tool(tool, args, read_timeout_seconds=self._timeout_s)
            return unwrap_result(result)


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
        _check(server, tool)
        if server == "net_probe":
            return await net_probe_server.probe(str(args.get("url", "")), self._resolver, self._connector)
        did = provider_inspector_server.parse_delivery_id(args.get("delivery_id"))
        if did is None:
            return {"error": "invalid_delivery_id"}
        if self._sessionmaker is None:
            raise RuntimeError("InProcessDiagnostics needs a sessionmaker for provider_inspector")
        async with self._sessionmaker() as session:
            return await provider_inspector_server.inspect(session, did)
