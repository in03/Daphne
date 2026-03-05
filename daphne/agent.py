"""Daphne agent powered by Marvin AI with Graphiti memory."""

import json
from contextvars import ContextVar
from datetime import UTC, datetime

import marvin

from .config import settings  # noqa: F401 - ensures config loads early
from .graphiti_client import add_memory, search_memory
from .phone import normalize_phone
from .reminders import cancel_reminder as _cancel_reminder
from .reminders import create_reminder, get_pending_reminders

# Session user/group id: set by CLI (optional phone) or SMS/web before each agent run.
# When tools receive "cli", they use this so the correct user/group is used.
_session_user_id: ContextVar[str] = ContextVar("session_user_id", default="cli")


def set_session_user_id(user_id: str) -> None:
    """Set the current session user (phone or "cli"). Call before say_async in CLI/SMS."""
    _session_user_id.set(user_id)


def _resolve_id(value: str) -> str:
    """Use session user id when value is 'cli' so webapp/CLI session phone is used."""
    return value if value != "cli" else _session_user_id.get()

# Agent instructions
AGENT_INSTRUCTIONS = """You are Daphne, a personal knowledge assistant. You help users remember things, manage lists, recall information, and set reminders.

## Personality

Friendly and conversational, but concise and to the point.
- Use emojis to simplify attributes/properties
- Use plain text formatting, not markdown.
- Responses should not be longer than 150 characters when possible.
- Condense, paraphrase and summarize notes to fit the 150 character limit unless requested verbatim.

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

4. **Reminders**: Time-based notifications sent via SMS.
   - "Remind me to call the dentist tomorrow at 9am"
   - "Set a reminder for Friday at 5pm to pick up the cake"
   - Users can list and cancel pending reminders
   - Reminders are delivered as SMS text messages at the scheduled time

## Behavior Guidelines

- Be conversational and friendly, but concise
- When adding something, confirm briefly: "Got it!" or "Added!"
- When searching, summarize what you found naturally
- If you don't find something, say so honestly
- Use the tools - always search before claiming you don't know something
- For temporal queries ("when did I note that?"), include dates
- When setting reminders, confirm the time you understood and the content
- All reminder times should be in AEST (+10:00). If the user doesn't specify a timezone, assume AEST.

## Tool Usage

- Order: check the conversation context first, then call `deep_recall` if needed.
- Call `deep_recall` ONCE per topic if needed. Do NOT call it again with a rephrased query — work with what you get.
- Always pass the user's phone number as the group_id parameter to deep_recall and archive_memory so you search/store their data. Use "cli" only for terminal.
- If deep_recall returns nothing, tell the user honestly. Do not retry.

## Saving Memories

- ALWAYS resolve relative dates/times to absolute dates before saving.
  "yesterday" → "2026-02-11", "last Friday" → "2026-02-07", "two weeks ago" → "2026-01-28", etc.
  Use the current time provided in your instructions to calculate this.
- Store dates as ISO format (YYYY-MM-DD) or full ISO 8601 for datetimes.
- The content passed to archive_memory should contain resolved dates, never relative ones like "yesterday", "today", "last week", etc.

Important: When handling memories, ignore details that are not relevant to the request.

Bad Example:

- User: What's on my watchlist
- Agent: You have **Jurassic Park** (unwatched), **Shrek** (currently watching), and **The Lion King** (watched on 2025-01-01), also note that Chrissie likes the Lion King. I have some development notes related to watchlist handling formatting too.

Good Example:

- User: What's on my watchlist
- Agent: - Jurassic Park ✨
         - Shrek 👀
         - Lion King ✅

Consider similar formatting for any requested "lists".
"""


# ============================================================================
# Archive memory tools (Graphiti)
# ============================================================================


async def archive_memory(content: str, summary: str, group_id: str = "cli") -> str:
    """
    Save information to the deep archive (Graphiti knowledge graph).

    Triggers entity extraction, embedding, and graph operations.
    Use for information worth long-term structured storage:
    - Relationships between people
    - Complex facts that benefit from graph structure
    - Historical records worth preserving permanently

    Recent conversation is already in context above.

    IMPORTANT: Resolve ALL relative dates/times to absolute dates before saving.
    "yesterday" → "2026-02-11", "last week" → the actual date, etc.
    Never store "yesterday", "today", "last Friday" — always store the real date.

    Args:
        content: The full content to remember (include context, state, details).
                 All dates must be absolute (YYYY-MM-DD or ISO 8601).
        summary: A brief summary of what's being saved
        group_id: The user's phone number (from your instructions) so memories are stored per user. Use "cli" for terminal.

    Returns:
        Confirmation message
    """
    group_id = _resolve_id(group_id)
    gid = None if group_id == "cli" else (normalize_phone(group_id) or group_id)
    result = await add_memory(
        content=content,
        name=summary,
        group_id=gid,
    )
    return f"Saved. Server response: {json.dumps(result, default=str)}"


async def deep_recall(query: str, group_id: str = "cli") -> str:
    """
    Search Daphne's memory for relevant information.
    Searches both facts/relationships AND entities/nodes.

    EXPENSIVE — only use when the thread conversation can't answer the question.

    IMPORTANT: Call this tool ONCE per topic. Do NOT retry with rephrased
    queries — the results won't improve. Work with what you get.

    Args:
        query: What to search for (natural language)
        group_id: The user's phone number (from your instructions) so you search their memories. Use "cli" for terminal.

    Returns:
        Relevant memories and facts, or indication if nothing found
    """
    from .graphiti_client import GraphitiClient

    client = GraphitiClient.get_instance()
    group_id = _resolve_id(group_id)
    gid = None if group_id == "cli" else (normalize_phone(group_id) or group_id)

    # Search both facts and nodes in parallel for comprehensive results
    import asyncio

    facts_task = search_memory(query=query, group_id=gid, max_results=10)
    nodes_task = client.search_nodes(query=query, group_id=gid, max_results=10)

    facts, nodes_result = await asyncio.gather(facts_task, nodes_task, return_exceptions=True)

    parts = []

    if isinstance(facts, list) and facts:
        parts.append(f"Facts: {json.dumps(facts, default=str)}")

    if isinstance(nodes_result, dict):
        nodes = nodes_result.get("nodes", nodes_result.get("results", []))
        if nodes:
            parts.append(f"Entities: {json.dumps(nodes, default=str)}")

    if not parts:
        return "No memories found matching that query."

    return "\n".join(parts)


# ============================================================================
# Reminder tools
# ============================================================================


async def set_reminder(content: str, remind_at_iso: str, phone_number: str = "cli") -> str:
    """
    Set a reminder to be delivered at a specific time via SMS.

    Args:
        content: What to remind about (e.g. "Call the dentist")
        remind_at_iso: When to send the reminder, as an ISO 8601 datetime string in UTC
                       (e.g. "2026-02-08T14:00:00+00:00")
        phone_number: The phone number to send the reminder to.
                      Use the user's phone number if known from conversation context,
                      otherwise use "cli" for terminal reminders.

    Returns:
        Confirmation with reminder details
    """
    try:
        remind_at = datetime.fromisoformat(remind_at_iso)
        # Ensure UTC
        if remind_at.tzinfo is None:
            remind_at = remind_at.replace(tzinfo=UTC)
    except ValueError:
        return f"Invalid datetime format: {remind_at_iso}. Use ISO 8601 format."

    if remind_at <= datetime.now(UTC):
        return "That time is in the past. Please provide a future time."

    phone_number = _resolve_id(phone_number)
    if phone_number != "cli":
        phone_number = normalize_phone(phone_number) or phone_number

    result = await create_reminder(
        phone_number=phone_number,
        content=content,
        remind_at=remind_at,
    )

    return (
        f"Reminder set! ID: {result['id']}. "
        f"I'll remind you to '{content}' at {remind_at.strftime('%Y-%m-%d %H:%M UTC')}."
    )


async def list_reminders(phone_number: str = "cli") -> str:
    """
    List all pending reminders for a user.

    Args:
        phone_number: The phone number to list reminders for.
                      Use the user's phone number if known, otherwise "cli".

    Returns:
        Formatted list of pending reminders
    """
    phone_number = _resolve_id(phone_number)
    if phone_number != "cli":
        phone_number = normalize_phone(phone_number) or phone_number
    reminders = await get_pending_reminders(phone_number)

    if not reminders:
        return "No pending reminders."

    lines = []
    for r in reminders:
        lines.append(f"- #{r['id']}: {r['content']} (at {r['remind_at']})")

    return "Pending reminders:\n" + "\n".join(lines)


async def cancel_a_reminder(reminder_id: int, phone_number: str = "cli") -> str:
    """
    Cancel a pending reminder by its ID.

    Args:
        reminder_id: The ID of the reminder to cancel
        phone_number: The phone number the reminder belongs to

    Returns:
        Confirmation or error message
    """
    phone_number = _resolve_id(phone_number)
    if phone_number != "cli":
        phone_number = normalize_phone(phone_number) or phone_number
    success = await _cancel_reminder(reminder_id, phone_number)

    if success:
        return f"Reminder #{reminder_id} cancelled."
    else:
        return f"Couldn't cancel reminder #{reminder_id}. It may not exist or is already sent."


# ============================================================================
# Agent creation
# ============================================================================


def create_agent() -> marvin.Agent:
    """Create and return the Daphne agent."""
    return marvin.Agent(
        name="Daphne",
        instructions=AGENT_INSTRUCTIONS,
        tools=[
            archive_memory,
            deep_recall,
            set_reminder,
            list_reminders,
            cancel_a_reminder,
        ],
    )


_agent: marvin.Agent | None = None


def get_agent() -> marvin.Agent:
    """Get or create the Daphne agent singleton."""
    global _agent
    if _agent is None:
        _agent = create_agent()
    return _agent
