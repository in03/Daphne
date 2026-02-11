"""Daphne agent powered by Marvin AI with Graphiti memory."""

import json
from datetime import UTC, datetime

import marvin

from .config import settings  # noqa: F401 - ensures config loads early
from .graphiti_client import add_memory, search_memory
from .reminders import cancel_reminder as _cancel_reminder
from .reminders import create_reminder, get_pending_reminders

# Agent instructions
AGENT_INSTRUCTIONS = """You are Daphne, a personal knowledge assistant. You help users remember things, manage lists, recall information, and set reminders.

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
"""


# ============================================================================
# Memory tools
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
            save_memory,
            recall,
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
