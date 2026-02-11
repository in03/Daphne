"""Graphiti client that talks to the MCP server over Streamable HTTP."""

import json

from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

from .config import settings


class GraphitiClient:
    """Client that calls the Graphiti MCP server."""

    _instance: "GraphitiClient | None" = None

    def __init__(self):
        self._mcp_url = settings.graphiti_mcp_url

    @classmethod
    def get_instance(cls) -> "GraphitiClient":
        """Get singleton instance."""
        if cls._instance is None:
            cls._instance = GraphitiClient()
        return cls._instance

    async def _call_tool(self, tool_name: str, arguments: dict) -> dict:
        """Call an MCP tool on the Graphiti server."""
        async with streamablehttp_client(url=self._mcp_url) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool(tool_name, arguments)

                # Parse the result content
                if result.content:
                    for block in result.content:
                        if hasattr(block, "text"):
                            try:
                                return json.loads(block.text)
                            except json.JSONDecodeError:
                                return {"result": block.text}
                return {"result": str(result)}

    async def add_memory(
        self,
        content: str,
        name: str = "user_message",
        group_id: str | None = None,
        source: str = "text",
    ) -> dict:
        """
        Add a memory/episode to the knowledge graph.

        Args:
            content: The content to store
            name: A name/label for this memory
            group_id: Group ID for multi-tenancy
            source: Episode source type - 'text', 'json', or 'message'

        Returns:
            Dict with episode details
        """
        group = group_id or settings.default_group_id

        return await self._call_tool("add_memory", {
            "name": name,
            "episode_body": content,
            "source": source,
            "source_description": f"Daphne memory: {name}",
            "group_id": group,
        })

    async def search_facts(
        self,
        query: str,
        group_id: str | None = None,
        max_results: int = 10,
    ) -> dict:
        """
        Search the knowledge graph for relevant facts.

        Args:
            query: Natural language search query
            group_id: Group ID to filter by
            max_results: Maximum number of results

        Returns:
            Dict with search results
        """
        group_ids = [group_id or settings.default_group_id]

        return await self._call_tool("search_memory_facts", {
            "query": query,
            "group_ids": group_ids,
            "max_facts": max_results,
        })

    async def search_nodes(
        self,
        query: str,
        group_id: str | None = None,
        max_results: int = 10,
    ) -> dict:
        """
        Search the knowledge graph for relevant nodes/entities.

        Args:
            query: Natural language search query
            group_id: Group ID to filter by
            max_results: Maximum number of results

        Returns:
            Dict with search results
        """
        group_ids = [group_id or settings.default_group_id]

        return await self._call_tool("search_nodes", {
            "query": query,
            "group_ids": group_ids,
            "max_nodes": max_results,
        })

    async def get_status(self) -> dict:
        """Check the MCP server status."""
        return await self._call_tool("get_status", {})


# Convenience functions for agent tools
async def add_memory(content: str, name: str = "user_message", group_id: str | None = None) -> dict:
    """Add a memory to the knowledge graph via MCP."""
    client = GraphitiClient.get_instance()
    return await client.add_memory(content, name, group_id)


async def search_memory(query: str, group_id: str | None = None, max_results: int = 10) -> list[dict]:
    """Search the knowledge graph via MCP."""
    client = GraphitiClient.get_instance()
    result = await client.search_facts(query, group_id, max_results)

    # Normalize to a list of facts
    if isinstance(result, dict):
        facts = result.get("facts", result.get("results", []))
        if isinstance(facts, list):
            return facts
        return [result]
    return []
