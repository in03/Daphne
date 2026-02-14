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
from .working_memory import delete_working_memory, set_working_memory

# Session user/group id: set by CLI (optional phone) or SMS/web before each agent run.
# When tools receive "cli", they use this so the CLI session phone is used if provided.
_session_user_id: ContextVar[str] = ContextVar("session_user_id", default="cli")


def set_session_user_id(user_id: str) -> None:
    """Set the current session user (phone or "cli"). Call before say_async in CLI/SMS."""
    _session_user_id.set(user_id)


def _resolve_id(value: str) -> str:
    """Use session user id when value is 'cli' so CLI session phone is used."""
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

## Retrieval

1. **Working memory first.** Read the "Working Memory" block in your instructions. If the answer is there, respond — no tool calls needed.
2. **`recall` if not found.** Search long-term memory. Call ONCE per topic — do not rephrase and retry. If nothing found, tell the user honestly.

## Saving

Use `update_context` for everything the user might ask about again soon. It's free and instant. Use it liberally — this is the primary way to remember things.
  - Example: user adds 5 movies to watchlist → ONE `update_context("watchlist", "Jurassic World ✨, Now You See Me 1-4 ✨")` call with all items.
  - Example: user says their name → `update_context("name", "Caleb")`

Use `save_memory` when information has **lasting value beyond the current session** AND involves relationships, people, or facts that benefit from structured knowledge. Batch related facts into ONE call. Examples:

  - "My sister Sarah lives in Melbourne, she loves horror movies" → save_memory (relationship + person + preferences, linked in the knowledge graph)
  - "Judah's favourite show is Bluey, he also likes Winnie the Pooh" → save_memory (person + preferences, useful for cross-referencing with lists)
  - "We had dinner with Dave and Tina last Friday at Mario's" → save_memory (event + people + place + date — resolve "last Friday" to the real date first)

Do NOT use save_memory for:
  - Simple list additions (use update_context)
  - Preferences with no relational context (use update_context)
  - Things already in working memory (already persisted)

Resolve relative dates to absolute before saving: "yesterday" → "2026-02-11", etc. Use ISO format.

Important: When retrieving or saving, ignore details not relevant to the request.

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
# Memory tools
# ============================================================================


async def update_context(key: str, value: str, user_id: str = "cli") -> str:
    """
    Update working memory with a key-value pair. FREE and instant.
    Use this to store persistent facts about the user: name, preferences,
    active list contents, current topics, etc.

    To remove a key, pass an empty string as value.

    Use clear, descriptive keys like:
    - "name", "timezone", "preferences"
    - "watchlist_items", "shopping_list_items"
    - "current_topic", "notes"

    Args:
        key: A descriptive label for this piece of context
        value: The content to store (empty string to delete)
        user_id: The user's phone number (from your instructions)

    Returns:
        Confirmation message
    """
    user_id = _resolve_id(user_id)
    if not value.strip():
        deleted = await delete_working_memory(user_id, key)
        if deleted:
            return f"Removed '{key}' from working memory."
        return f"Key '{key}' was not in working memory."

    await set_working_memory(user_id, key, value)
    return f"Working memory updated: {key}"


# ============================================================================
# Memory: recall (Graphiti search) and save_memory (Graphiti ingest)
# ============================================================================


async def recall(query: str, group_id: str = "cli") -> str:
    """
    Search long-term memory for relevant information.
    Searches both facts/relationships AND entities/nodes in the knowledge graph.

    Call ONCE per topic. Do NOT retry with a rephrased query — work with what you get.

    Args:
        query: What to search for (natural language)
        group_id: The user's phone number (from your instructions). Use "cli" for terminal.

    Returns:
        Relevant memories and facts, or indication if nothing found
    """
    from .graphiti_client import GraphitiClient

    client = GraphitiClient.get_instance()
    group_id = _resolve_id(group_id)
    gid = None if group_id == "cli" else (normalize_phone(group_id) or group_id)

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


async def save_memory(content: str, summary: str, group_id: str = "cli") -> str:
    """
    Save information to long-term memory (knowledge graph).
    Use for relationships, people, events, and facts with lasting value.
    Batch related facts into a SINGLE call.

    For active/current context (lists, preferences), prefer `update_context`.

    Resolve ALL relative dates to absolute before saving:
    "yesterday" → the actual date, "last Friday" → YYYY-MM-DD, etc.

    Args:
        content: The full content to remember. All dates must be absolute.
        summary: A brief label for what's being saved.
        group_id: The user's phone number (from your instructions). Use "cli" for terminal.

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
            update_context,   # working memory (free, use liberally)
            recall,           # search long-term memory (Graphiti)
            save_memory,      # save to long-term memory (Graphiti)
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
