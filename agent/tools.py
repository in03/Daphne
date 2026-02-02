"""
Native ADK function tools for Daphne.

These tools wrap the database operations to provide a clean interface
for the ADK agent. Each tool is a simple Python function that the
agent can call during reasoning.
"""

import asyncio
import re
from datetime import UTC, datetime, timedelta
from typing import Any

# Import database functions from the main src module
import sys
from pathlib import Path

# Add parent directory to path so we can import from src
sys.path.insert(0, str(Path(__file__).parent.parent))

# Load environment variables from parent directory's .env
from dotenv import load_dotenv
env_path = Path(__file__).parent.parent / ".env"
if env_path.exists():
    load_dotenv(env_path)

from src.database import (
    cancel_reminder,
    connect_entities,
    create_note,
    create_reminder,
    find_entity,
    get_all_relationship_types,
    get_entity_connections,
    get_graph_schema,
    get_or_create_user,
    get_pending_reminders,
    get_recent_conversation_context,
    get_recent_notes,
    query_completed,
    query_relations,
    query_stale,
    relate,
    save_conversation_context,
    search_notes,
    unrelate,
    update_relation,
)


def parse_relative_time(time_str: str) -> datetime | None:
    """Parse relative time expressions like 'in 5 minutes', 'tomorrow at 9am'."""
    time_str = time_str.lower().strip()
    now = datetime.now(UTC)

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
# GRAPH RELATIONSHIP TOOLS
# ============================================================================


async def add_relation(
    user_id: str,
    relationship: str,
    item: str,
    item_type: str | None = None,
    state: str | None = None,
    note: str | None = None,
    where: str | None = None,
) -> dict:
    """
    Create a relationship from the user to an item.
    This is how "lists" work - the relationship type IS the list.
    
    IMPORTANT: Parse user input into structured fields:
    - item: The CORE thing (just "milk", not "milk from coles")
    - note: Any context, reason, or detail ("aldi was out", "sarah recommended")
    - where: Location context ("from coles", "at woolies")
    - state: Current state (pending, in_progress, done, blocked)
    
    Examples:
    - "Buy milk" → item="milk", relationship="BUY"
    - "Get milk from Coles" → item="milk", relationship="BUY", where="coles"
    - "Watch X-Men" → item="X-Men", relationship="WATCH"
    - "Watching Shrek rn" → item="Shrek", relationship="WATCH", state="in_progress"

    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type (WATCH, BUY, READ, REMEMBER, etc.)
        item: The core entity name - just the thing itself, no context
        item_type: Optional type hint (movie, show, book, grocery, fact, etc.)
        state: Optional state (pending, in_progress, done, blocked, paused)
        note: Optional context, reason, or notes about this item
        where: Optional location context (store, place, etc.)

    Returns:
        Dict with entity, relationship, and properties
    """
    await get_or_create_user(user_id)
    properties = {}
    if state:
        properties["state"] = state
    if note:
        properties["note"] = note
    if where:
        properties["where"] = where
    result = await relate(user_id, relationship, item, item_type, properties if properties else None)
    return {
        "status": "success",
        "entity": result["entity"],
        "relationship": result["relationship"],
        "message": f"Added '{result['entity']}' to {relationship.lower()} list"
    }


async def remove_relation(user_id: str, relationship: str, item: str) -> dict:
    """
    Remove a relationship from the user to something.
    
    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type to remove
        item: The entity name to disconnect from

    Returns:
        Dict with status and message
    """
    removed = await unrelate(user_id, relationship, item)
    if removed:
        return {"status": "success", "message": f"Removed '{item}' from {relationship.lower()} list"}
    else:
        return {"status": "not_found", "message": f"Could not find '{item}' in {relationship.lower()} list"}


async def update_state(
    user_id: str,
    relationship: str,
    item: str,
    state: str | None = None,
    note: str | None = None,
    where: str | None = None,
) -> dict:
    """
    Update the state and/or add context to an existing relationship.
    
    Common states:
    - pending: Not started (default when created)
    - in_progress: Started but not finished
    - done: Completed
    - blocked: Can't proceed (include reason in note)
    - paused: Intentionally set aside
    
    Examples:
    - "I watched Shrek" → update_state(item="Shrek", relationship="WATCH", state="done")
    - "No milk at Aldi" → update_state(item="milk", relationship="BUY", state="blocked", note="out of stock")
    
    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type (WATCH, BUY, READ, etc.)
        item: The entity name to update
        state: New state (done, in_progress, blocked, paused, cancelled, etc.)
        note: Context to preserve
        where: Location context
    """
    properties: dict[str, Any] = {"updated_at": datetime.now(UTC).isoformat()}
    if state:
        properties["state"] = state.lower()
        if state.lower() == "done":
            properties["completed_at"] = datetime.now(UTC).isoformat()
    if note:
        properties["note"] = note
    if where:
        properties["where"] = where
    result = await update_relation(user_id, relationship, item, properties)
    if result:
        return {
            "status": "success",
            "entity": result["entity"],
            "new_state": state,
            "message": f"Updated '{result['entity']}' - state: {state}"
        }
    else:
        return {"status": "not_found", "message": f"Could not find '{item}' in {relationship.lower()} list"}


async def get_list(user_id: str, relationship: str, include_done: bool = False) -> dict:
    """
    Get everything with a particular relationship type.
    
    Examples:
    - "What's on my watch list?" → get_list(user, "WATCH")
    - "What have I watched?" → get_list(user, "WATCH", include_done=True)
    
    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type (WATCH, BUY, READ, etc.)
        include_done: If True, include completed items

    Returns:
        Dict with items grouped by state
    """
    items = await query_relations(user_id, relationship, include_completed=include_done)
    
    if not items:
        return {"status": "empty", "items": [], "message": f"Your {relationship.lower()} list is empty"}
    
    # Group by state
    grouped = {"in_progress": [], "pending": [], "blocked": [], "done": []}
    for item in items:
        props = item.get("properties", {})
        item_state = props.get("state", "pending")
        item_data = {
            "name": item["name"],
            "type": item.get("type"),
            "note": props.get("note"),
            "where": props.get("where")
        }
        if item_state in grouped:
            grouped[item_state].append(item_data)
        else:
            grouped["pending"].append(item_data)
    
    return {
        "status": "success",
        "relationship": relationship,
        "total": len(items),
        "in_progress": grouped["in_progress"],
        "pending": grouped["pending"],
        "blocked": grouped["blocked"],
        "done": grouped["done"] if include_done else []
    }


async def get_completed(user_id: str, relationship: str, days: int | None = None) -> dict:
    """
    Get things you've completed (watched, read, bought, etc.).
    
    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type
        days: Optional - only show items from last N days
    """
    items = await query_completed(user_id, relationship, since_days=days)
    
    if not items:
        return {"status": "empty", "items": [], "message": f"No completed {relationship.lower()} items found"}
    
    return {
        "status": "success",
        "relationship": relationship,
        "items": [{"name": i["name"], "completed_at": i.get("completed_at")} for i in items]
    }


async def explore_graph(user_id: str) -> dict:
    """
    Explore the user's knowledge graph structure.
    
    Shows what relationship types exist with counts and examples.
    Use this to understand what patterns the user already has
    before creating new relationship types.
    
    Args:
        user_id: The unique identifier for the user
    """
    schema = await get_graph_schema(user_id)
    
    if not schema.get("relationships"):
        return {"status": "empty", "message": "Knowledge graph is empty"}
    
    return {
        "status": "success",
        "relationships": schema["relationships"],
        "entity_connections": schema.get("entity_connections", {})
    }


async def find_thing(user_id: str, thing: str) -> dict:
    """
    Find what lists/relationships contain something.
    Useful for disambiguation or checking if something exists.
    
    Args:
        user_id: The unique identifier for the user
        thing: The thing to search for
    """
    found = await find_entity(user_id, thing)
    
    if not found:
        return {"status": "not_found", "message": f"'{thing}' was not found in any lists"}
    
    return {
        "status": "found",
        "results": [{"name": f["name"], "relationship": f["relationship"]} for f in found]
    }


async def get_all_lists(user_id: str) -> dict:
    """
    Get all the "lists" (relationship types) a user has.
    
    Args:
        user_id: The unique identifier for the user
    """
    rel_types = await get_all_relationship_types(user_id)
    
    if not rel_types:
        return {"status": "empty", "lists": [], "message": "No lists yet"}
    
    return {"status": "success", "lists": rel_types}


# ============================================================================
# ENTITY CONNECTION TOOLS
# ============================================================================


async def connect(
    user_id: str,
    from_thing: str,
    relationship: str,
    to_thing: str,
    from_type: str | None = None,
    to_type: str | None = None,
) -> dict:
    """
    Connect two things together (not user to thing, but thing to thing).
    Use this for associations, relationships between entities, etc.
    
    Examples:
    - "John works at Acme" → connect("John", "WORKS_AT", "Acme Corp")
    - "Judah is my son" → connect("Judah", "IS_CHILD_OF", user_id) or connect(user_id, "HAS_CHILD", "Judah")
    - "Judah loves Winnie the Pooh" → connect("Judah", "LOVES", "Winnie the Pooh")
    
    Args:
        user_id: For ownership tracking
        from_thing: The source entity
        relationship: The relationship type
        to_thing: The target entity
        from_type: Optional type of source (person, place, movie)
        to_type: Optional type of target
    """
    result = await connect_entities(user_id, from_thing, relationship, to_thing, from_type, to_type)
    return {
        "status": "success",
        "from": result["from_entity"],
        "relationship": result["relationship"],
        "to": result["to_entity"],
        "message": f"Connected {result['from_entity']} → {result['relationship']} → {result['to_entity']}"
    }


async def get_connections(user_id: str, thing: str) -> dict:
    """
    Get all connections to/from something.
    
    Args:
        user_id: The unique identifier for the user
        thing: The thing to get connections for
    """
    result = await get_entity_connections(user_id, thing)
    
    if not result:
        return {"status": "not_found", "message": f"'{thing}' has no connections"}
    
    return {
        "status": "success",
        "entity": result["entity"],
        "outgoing": result.get("outgoing", []),
        "incoming": result.get("incoming", [])
    }


# ============================================================================
# REMINDER TOOLS
# ============================================================================


async def set_reminder(
    user_id: str,
    content: str,
    when: str,
    related_to: str | None = None,
) -> dict:
    """
    Set a reminder for the user.
    
    Args:
        user_id: The unique identifier for the user
        content: What to remind the user about
        when: When to send the reminder (e.g., "in 30 minutes", "tomorrow at 9am")
        related_to: Optional - entity name to link the reminder to
    """
    scheduled_at = parse_relative_time(when)
    
    if not scheduled_at:
        return {
            "status": "error",
            "message": f"Could not understand '{when}'. Try 'in 30 minutes' or 'tomorrow at 9am'"
        }
    
    related = [related_to] if related_to else None
    reminder = await create_reminder(user_id, content, scheduled_at, related)
    formatted_time = scheduled_at.strftime("%B %d at %I:%M %p")
    
    return {
        "status": "success",
        "content": content,
        "scheduled_at": formatted_time,
        "message": f"Reminder set: '{content}' for {formatted_time}"
    }


async def list_reminders(user_id: str) -> dict:
    """
    List all pending reminders for a user.
    
    Args:
        user_id: The unique identifier for the user
    """
    reminders = await get_pending_reminders(user_id)
    
    if not reminders:
        return {"status": "empty", "reminders": [], "message": "No pending reminders"}
    
    return {
        "status": "success",
        "reminders": [{"content": r["content"], "scheduled_at": r.get("scheduled_at")} for r in reminders]
    }


async def cancel_user_reminder(user_id: str, reminder_content: str) -> dict:
    """
    Cancel a pending reminder by content match.
    
    Args:
        user_id: The unique identifier for the user
        reminder_content: Part of the reminder content to match
    """
    reminders = await get_pending_reminders(user_id)
    matching = [r for r in reminders if reminder_content.lower() in r["content"].lower()]
    
    if not matching:
        status = "not_found"
        result = None
    elif len(matching) > 1:
        status = "multiple"
        result = matching
    else:
        cancelled = await cancel_reminder(user_id, matching[0]["id"])
        status = "cancelled" if cancelled else "error"
        result = matching[0] if cancelled else None
    
    if status == "not_found":
        return {"status": "not_found", "message": f"No reminder matching '{reminder_content}'"}
    if status == "multiple":
        return {"status": "multiple", "matches": [r["content"] for r in result], "message": "Multiple reminders match"}
    if status == "cancelled":
        return {"status": "success", "message": f"Cancelled reminder: '{result['content']}'"}
    return {"status": "error", "message": "Could not cancel reminder"}


# ============================================================================
# NOTES TOOLS
# ============================================================================


async def save_note(
    user_id: str,
    content: str,
    tags: str | None = None,
    related_to: str | None = None,
) -> dict:
    """
    Save a note or thought, optionally linked to entities.
    
    Args:
        user_id: The unique identifier for the user
        content: The note content
        tags: Optional comma-separated tags
        related_to: Optional comma-separated entity names to link to
    """
    tags_list = [t.strip() for t in tags.split(",")] if tags else None
    related_list = [r.strip() for r in related_to.split(",")] if related_to else None
    await create_note(user_id, content, tags_list, related_list)
    return {"status": "success", "message": "Note saved"}


async def find_notes(user_id: str, query: str) -> dict:
    """
    Search through saved notes.
    
    Args:
        user_id: The unique identifier for the user
        query: Search query (matches content and tags)
    """
    notes = await search_notes(user_id, query)
    
    if not notes:
        return {"status": "empty", "notes": [], "message": f"No notes matching '{query}'"}
    
    return {
        "status": "success",
        "notes": [{"content": n["content"], "tags": n.get("tags", [])} for n in notes]
    }


async def recent_notes(user_id: str, count: int = 5) -> dict:
    """
    Get the most recent notes.
    
    Args:
        user_id: The unique identifier for the user
        count: Number of notes to retrieve (default 5)
    """
    notes = await get_recent_notes(user_id, limit=count)
    
    if not notes:
        return {"status": "empty", "notes": [], "message": "No notes yet"}
    
    return {
        "status": "success",
        "notes": [{"content": n["content"], "tags": n.get("tags", [])} for n in notes]
    }


# ============================================================================
# ALL TOOLS LIST
# ============================================================================

ALL_TOOLS = [
    # Graph relationships
    add_relation,
    remove_relation,
    update_state,
    get_list,
    get_completed,
    explore_graph,
    find_thing,
    get_all_lists,
    # Entity connections
    connect,
    get_connections,
    # Reminders
    set_reminder,
    list_reminders,
    cancel_user_reminder,
    # Notes
    save_note,
    find_notes,
    recent_notes,
]
