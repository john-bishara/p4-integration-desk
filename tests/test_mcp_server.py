import asyncio
import json

from mcp import Client

from desk.faults import inject
from desk.mcp_server import build_server
from desk.tools import TOOL_NAMES


def test_mcp_server_exposes_the_same_tools_and_audits_calls(app):
    did = asyncio.run(inject(app, "missing_scope"))
    server = build_server(app)

    async def go():
        async with Client(server) as client:
            tools = await client.list_tools()
            result = await client.call_tool("get_delivery", {"delivery_id": did})
            return tools, result

    tools, result = asyncio.run(go())
    assert sorted(t.name for t in tools.tools) == sorted(TOOL_NAMES)
    text = result.content[0].text
    assert json.loads(text)["status_code"] == 403
    assert app.state.db.one("SELECT actor FROM audit WHERE action='tool:get_delivery'")["actor"] == "mcp"
