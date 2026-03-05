"""Quick script to list available MCP tools."""
import asyncio

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from daphne.config import settings


async def main():
    print(f"Connecting to: {settings.graphiti_mcp_url}")
    async with streamablehttp_client(url=settings.graphiti_mcp_url) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            response = await session.list_tools()
            for tool in response.tools:
                desc = (tool.description or "")[:80]
                print(f"  - {tool.name}: {desc}")

asyncio.run(main())
