"""
FastMCP Server for Daphne - Personal Knowledge Management

Exposes tools for list management, reminders, and notes
to be used by ElevenLabs conversational AI agents.
"""

from datetime import datetime, timezone, timedelta
from typing import Optional
import re

from fastmcp import FastMCP
from fastmcp.server.auth import StaticTokenVerifier

from .config import settings
from .database import (
    get_session,
    get_or_create_user,
    get_or_create_list,
    add_item_to_list,
    remove_item_from_list,
    get_list_items,
    get_all_user_lists,
    find_item_in_lists,
    create_reminder,
    get_pending_reminders,
    cancel_reminder,
    create_note,
    search_notes,
    get_recent_notes,
    save_conversation_context,
    get_recent_conversation_context,
)

# Configure auth if token is set
_auth = None
if settings.mcp_auth_token:
    import logging
    _logger = logging.getLogger(__name__)
    _logger.info(f"MCP auth enabled, token length: {len(settings.mcp_auth_token)}")
    # StaticTokenVerifier expects dict of token -> claims
    _auth = StaticTokenVerifier(
        tokens={settings.mcp_auth_token: {"client_id": "elevenlabs", "scopes": ["mcp:tools"]}}
    )

# Initialize FastMCP server
mcp = FastMCP(
    name="daphne",
    instructions="""
    You are Daphne, a personal knowledge management assistant.
    You help users manage lists (watchlists, grocery lists, todo lists, etc.),
    set reminders, and store notes.
    
    When a user wants to remove an item but it exists in multiple lists,
    ask which list they mean before proceeding.
    
    For ambiguous requests, take the "least destructive action" - 
    prefer doing nothing or asking for clarification over deleting data.
    """,
    auth=_auth,
)


def parse_relative_time(time_str: str) -> Optional[datetime]:
    """
    Parse relative time expressions like "in 5 minutes", "in 2 hours", "tomorrow at 9am".
    Returns None if parsing fails.
    """
    time_str = time_str.lower().strip()
    now = datetime.now(timezone.utc)

    # Pattern: "in X minutes/hours/days"
    in_pattern = r"in\s+(\d+)\s+(minute|minutes|hour|hours|day|days)"
    match = re.match(in_pattern, time_str)
    if match:
        amount = int(match.group(1))
        unit = match.group(2)
        if "minute" in unit:
            return now + timedelta(minutes=amount)
        elif "hour" in unit:
            return now + timedelta(hours=amount)
        elif "day" in unit:
            return now + timedelta(days=amount)

    # Pattern: "tomorrow" or "tomorrow at HH:MM"
    if time_str.startswith("tomorrow"):
        tomorrow = now + timedelta(days=1)
        time_match = re.search(r"at\s+(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", time_str)
        if time_match:
            hour = int(time_match.group(1))
            minute = int(time_match.group(2) or 0)
            ampm = time_match.group(3)
            if ampm == "pm" and hour < 12:
                hour += 12
            elif ampm == "am" and hour == 12:
                hour = 0
            return tomorrow.replace(hour=hour, minute=minute, second=0, microsecond=0)
        return tomorrow.replace(hour=9, minute=0, second=0, microsecond=0)

    return None


# ============================================================================
# LIST MANAGEMENT TOOLS
# ============================================================================


@mcp.tool()
async def add_to_list(user_id: str, list_name: str, item: str) -> str:
    """
    Add an item to a user's list. Creates the list if it doesn't exist.

    Args:
        user_id: The unique identifier for the user
        list_name: Name of the list (e.g., "grocery", "watchlist", "movies", "tv shows")
        item: The item to add to the list

    Returns:
        Confirmation message
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        await add_item_to_list(session, user.id, list_name, item)
        return f"Added '{item}' to your {list_name}."


@mcp.tool()
async def remove_from_list(user_id: str, list_name: str, item: str) -> str:
    """
    Remove an item from a user's list.

    Args:
        user_id: The unique identifier for the user
        list_name: Name of the list to remove from
        item: The item to remove (case-insensitive match)

    Returns:
        Confirmation message or error if not found
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        removed = await remove_item_from_list(session, user.id, list_name, item)

        if removed:
            return f"Removed '{item}' from your {list_name}."
        else:
            return f"Could not find '{item}' in your {list_name}."


@mcp.tool()
async def get_list(user_id: str, list_name: str) -> str:
    """
    Get all items in a user's list.

    Args:
        user_id: The unique identifier for the user
        list_name: Name of the list to retrieve

    Returns:
        Formatted list of items or message if empty
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        items = await get_list_items(session, user.id, list_name)

        if not items:
            return f"Your {list_name} is empty."

        items_text = "\n".join(f"• {item.content}" for item in items)
        return f"Your {list_name} ({len(items)} items):\n{items_text}"


@mcp.tool()
async def get_all_lists(user_id: str) -> str:
    """
    Get all list names for a user.

    Args:
        user_id: The unique identifier for the user

    Returns:
        List of all list names the user has
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        lists = await get_all_user_lists(session, user.id)

        if not lists:
            return "You don't have any lists yet."

        lists_text = "\n".join(f"• {lst.name}" for lst in lists)
        return f"Your lists:\n{lists_text}"


@mcp.tool()
async def find_item(user_id: str, item: str) -> str:
    """
    Find which lists contain a specific item. Useful for disambiguation
    when removing items that might exist in multiple lists.

    Args:
        user_id: The unique identifier for the user
        item: The item to search for

    Returns:
        List of lists containing the item
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        found = await find_item_in_lists(session, user.id, item)

        if not found:
            return f"'{item}' was not found in any of your lists."

        if len(found) == 1:
            list_obj, item_obj = found[0]
            return f"'{item}' is in your {list_obj.name}."

        lists_text = ", ".join(list_obj.name for list_obj, _ in found)
        return f"'{item}' is in multiple lists: {lists_text}. Which list did you mean?"


# ============================================================================
# REMINDER TOOLS
# ============================================================================


@mcp.tool()
async def set_reminder(
    user_id: str,
    content: str,
    when: str,
) -> str:
    """
    Set a reminder for the user. Supports relative time expressions.

    Args:
        user_id: The unique identifier for the user
        content: What to remind the user about
        when: When to send the reminder (e.g., "in 30 minutes", "in 2 hours", "tomorrow at 9am")

    Returns:
        Confirmation with the scheduled time
    """
    scheduled_at = parse_relative_time(when)

    if not scheduled_at:
        return (
            f"I couldn't understand '{when}'. "
            "Try something like 'in 30 minutes', 'in 2 hours', or 'tomorrow at 9am'."
        )

    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        reminder = await create_reminder(session, user.id, content, scheduled_at)

        # Format the time nicely
        formatted_time = scheduled_at.strftime("%B %d at %I:%M %p")
        return f"Reminder set: '{content}' for {formatted_time}. (ID: {reminder.id})"


@mcp.tool()
async def list_reminders(user_id: str) -> str:
    """
    List all pending reminders for a user.

    Args:
        user_id: The unique identifier for the user

    Returns:
        Formatted list of pending reminders
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        reminders = await get_pending_reminders(session, user.id)

        if not reminders:
            return "You don't have any pending reminders."

        reminders_text = []
        for r in reminders:
            formatted_time = r.scheduled_at.strftime("%b %d at %I:%M %p")
            reminders_text.append(f"• [{r.id}] {r.content} - {formatted_time}")

        return f"Your pending reminders:\n" + "\n".join(reminders_text)


@mcp.tool()
async def cancel_user_reminder(user_id: str, reminder_id: int) -> str:
    """
    Cancel a pending reminder.

    Args:
        user_id: The unique identifier for the user
        reminder_id: The ID of the reminder to cancel

    Returns:
        Confirmation or error message
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        cancelled = await cancel_reminder(session, reminder_id, user.id)

        if cancelled:
            return f"Reminder {reminder_id} has been cancelled."
        else:
            return f"Could not find reminder {reminder_id}, or it's already been sent/cancelled."


# ============================================================================
# NOTES / SCRATCHPAD TOOLS
# ============================================================================


@mcp.tool()
async def save_note(
    user_id: str,
    content: str,
    tags: Optional[str] = None,
) -> str:
    """
    Save a note or idea to the scratchpad.

    Args:
        user_id: The unique identifier for the user
        content: The note content
        tags: Optional comma-separated tags for organization

    Returns:
        Confirmation message
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        tags_list = [t.strip() for t in tags.split(",")] if tags else None
        note = await create_note(session, user.id, content, tags_list)
        return f"Note saved. (ID: {note.id})"


@mcp.tool()
async def find_notes(user_id: str, query: str) -> str:
    """
    Search through saved notes.

    Args:
        user_id: The unique identifier for the user
        query: Search query (matches content and tags)

    Returns:
        Matching notes
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        notes = await search_notes(session, user.id, query)

        if not notes:
            return f"No notes found matching '{query}'."

        notes_text = []
        for n in notes:
            tags_str = f" [{n.tags}]" if n.tags else ""
            date_str = n.created_at.strftime("%b %d")
            notes_text.append(f"• {n.content}{tags_str} ({date_str})")

        return f"Found {len(notes)} notes:\n" + "\n".join(notes_text)


@mcp.tool()
async def recent_notes(user_id: str, count: int = 5) -> str:
    """
    Get the most recent notes.

    Args:
        user_id: The unique identifier for the user
        count: Number of notes to retrieve (default 5)

    Returns:
        Recent notes
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        notes = await get_recent_notes(session, user.id, limit=count)

        if not notes:
            return "You don't have any notes yet."

        notes_text = []
        for n in notes:
            tags_str = f" [{n.tags}]" if n.tags else ""
            date_str = n.created_at.strftime("%b %d")
            notes_text.append(f"• {n.content}{tags_str} ({date_str})")

        return f"Recent notes:\n" + "\n".join(notes_text)


# ============================================================================
# CONTEXT MANAGEMENT TOOLS
# ============================================================================


@mcp.tool()
async def save_context(
    user_id: str,
    summary: str,
    topics: Optional[str] = None,
    conversation_id: Optional[str] = None,
) -> str:
    """
    Save conversation context for continuity across sessions.
    Call this when a conversation contains important context that should
    be available in future conversations.

    Args:
        user_id: The unique identifier for the user
        summary: A summary of the conversation or important context
        topics: Optional comma-separated topics discussed
        conversation_id: Optional ID of the current conversation

    Returns:
        Confirmation message
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        topics_list = [t.strip() for t in topics.split(",")] if topics else None
        # Context expires after 24 hours by default
        expires = datetime.now(timezone.utc) + timedelta(hours=24)

        await save_conversation_context(
            session, user.id, summary, conversation_id, topics_list, expires
        )
        return "Context saved for future conversations."


@mcp.tool()
async def get_context(user_id: str) -> str:
    """
    Retrieve recent conversation context for the user.
    Use this when starting a conversation that might need prior context.

    Args:
        user_id: The unique identifier for the user

    Returns:
        Recent conversation summaries
    """
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        contexts = await get_recent_conversation_context(session, user.id)

        if not contexts:
            return "No recent conversation context available."

        context_text = []
        for ctx in contexts:
            topics_str = f" (Topics: {ctx.topics})" if ctx.topics else ""
            context_text.append(f"• {ctx.summary}{topics_str}")

        return "Recent context:\n" + "\n".join(context_text)



