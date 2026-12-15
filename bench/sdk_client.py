"""Protocol check with the official MCP Python SDK client (stdio): initialize, list tools, call read-only tools."""
import asyncio
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

REPO = Path(__file__).resolve().parent.parent


async def main():
    params = StdioServerParameters(command=sys.executable, args=[str(REPO / "reflex_mcp.py")])
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            init = await s.initialize()
            print("server:", init.server_info.name, init.server_info.version, "protocol", init.protocol_version)
            print("instructions:", (init.instructions or "")[:60], "...")
            tools = (await s.list_tools()).tools
            print("tools:", len(tools), [t.name for t in tools])
            for name, args in [("reflex_control", {"action": "status"}), ("reflex_state", {}),
                               ("reflex_read", {"window": "screen", "region": [0, 0, 400, 60]}),
                               ("reflex_look", {"region": "0,0,320,200"})]:
                res = await s.call_tool(name, args)
                kinds = [c.type for c in res.content]
                print(f"{name}: isError={res.is_error} content={kinds}")
                if res.is_error:
                    print("   ", res.content[-1].text[:300])


asyncio.run(main())
