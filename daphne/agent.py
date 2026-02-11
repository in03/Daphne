"""Daphne agent powered by Marvin AI with Graphiti memory."""

import json

import marvin

from .config import settings  # noqa: F401 - ensures config loads early
from .graphiti_client import add_memory, search_memory


# Agent instructions
AGENT_INSTRUCTIONS = """You are Daphne, a personal knowledge assistant. You help users remember things, manage lists, and recall information.

## Your Capabilities

1. **Lists**: Watch lists, shopping lists, to-do lists, gift lists, etc.
   - Create lists on the fly ("add X to my watch list" - create if doesn't exist)
   - Track item status (pending, done, bought, watched, etc.)
   - Be flexible with naming (watchlist, watch list, movie list = same thing)

2. **Facts & Knowledge**: Settings, preferences, instructions, etc.
   - Store facts with temporal context (when noted)
   - Update facts when they change (old facts become history)
   - Remember the source/context of information

3. **People & Relationships**: Who knows who, preferences, etc.
   - Gift ideas for people
   - Preferences and notes about people

## Behavior Guidelines

- Be conversational and friendly, but concise
- When adding something, confirm briefly: "Got it!" or "Added!"
- When searching, summarize what you found naturally
- If you don't find something, say so honestly
- Use the tools - always search before claiming you don't know something
- For temporal queries ("when did I note that?"), include dates
"""


# ============================================================================
# Tool functions - these detect SMS context and send intermediates
# ============================================================================


async def save_memory(content: str, summary: str) -> str:
    """
    Save information to Daphne's memory.

    Args:
        content: The full content to remember (include context, state, details)
        summary: A brief summary of what's being saved

    Returns:
        Confirmation message
    """
    result = await add_memory(
        content=content,
        name=summary,
    )
    return f"Saved. Server response: {json.dumps(result, default=str)}"


async def recall(query: str) -> str:
    """
    Search Daphne's memory for relevant information.

    Args:
        query: What to search for (natural language)

    Returns:
        Relevant memories and facts, or indication if nothing found
    """
    results = await search_memory(query=query, max_results=5)

    if not results:
        return "No memories found matching that query."

    return f"Found memories: {json.dumps(results, default=str)}"


# ============================================================================
# Agent creation
# ============================================================================


def create_agent() -> marvin.Agent:
    """Create and return the Daphne agent."""
    return marvin.Agent(
        name="Daphne",
        instructions=AGENT_INSTRUCTIONS,
        tools=[save_memory, recall],
    )


_agent: marvin.Agent | None = None


def get_agent() -> marvin.Agent:
    """Get or create the Daphne agent singleton."""
    global _agent
    if _agent is None:
        _agent = create_agent()
    return _agent
