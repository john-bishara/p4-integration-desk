"""A stdio MCP server for DiagnosticsClient lifecycle tests, started as a script (not imported by the suite).

Its tools have the production names so `DiagnosticsClient.call` accepts it. It reports its own pid and
environment, and can die or hang on request (once only, via a marker file, so a retry on a fresh child succeeds):

    {"die_once": path}   first call: create path, then exit the process mid-call
    {"hang_once": path}  first call: create path, then block the whole process for 60 s
    {"hang": true}       block for 60 s every time
    {"sleep": 0.5}       await (non-blocking) before answering
"""

from __future__ import annotations

import asyncio
import os
import time
from pathlib import Path
from typing import Any

from mcp.server import MCPServer

server = MCPServer("fake-diagnostics")


def _first_time(marker: Any) -> bool:
    if not isinstance(marker, str):
        return False
    path = Path(marker)
    if path.exists():
        return False
    path.write_text(str(os.getpid()), encoding="utf-8")
    return True


@server.tool()
async def probe_endpoint(
    url: str = "", die_once: str | None = None, hang_once: str | None = None, hang: bool = False, sleep: float = 0
) -> dict[str, Any]:
    if _first_time(die_once):
        os._exit(3)
    if hang or _first_time(hang_once):
        time.sleep(60)  # blocks the event loop on purpose: the child cannot even read its stdin
    if sleep:
        await asyncio.sleep(sleep)
    return {"pid": os.getpid(), "env": sorted(os.environ), "url": url, "error": None}


@server.tool()
async def inspect_delivery(delivery_id: str = "") -> dict[str, Any]:
    return {"pid": os.getpid(), "env": sorted(os.environ), "delivery_id": delivery_id}


if __name__ == "__main__":
    server.run()
