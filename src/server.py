"""
FastMCP Server for Daphne - Personal Knowledge Graph

Exposes graph-native tools for flexible knowledge management:
- Relations: connect/disconnect user to entities via typed relationships
- Queries: traverse the graph to answer questions
- Notes: freeform thoughts, optionally linked to entities
- Reminders: time-based notifications

The key insight: there are no predefined "lists" - relationship types
emerge organically from user intent (WATCH, BUY, READ, REMEMBER, etc.)
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from fastmcp import FastMCP
from fastmcp.server.auth import StaticTokenVerifier

from .config import settings
from .database import (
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

# Configure auth if token is set
_auth = None
if settings.mcp_auth_token:
    import logging
    _logger = logging.getLogger(__name__)
    _logger.info(f"MCP auth enabled, token length: {len(settings.mcp_auth_token)}")
    _auth = StaticTokenVerifier(
        tokens={settings.mcp_auth_token: {"client_id": "elevenlabs", "scopes": ["mcp:tools"]}}
    )

# Initialize FastMCP server
mcp = FastMCP(
    name="daphne",
    instructions="""
    You are Daphne, a personal knowledge graph assistant.
    
    You help users manage their personal knowledge through natural relationships:
    - "Watch X-Men" creates a WATCH relationship to X-Men
    - "Add Shrek to my watch list" also creates a WATCH relationship
    - "I watched Shrek" marks the relationship as completed with a timestamp
    - "What's on my watch list?" finds things with WATCH relationship and no completed date
    
    Relationship types emerge from user intent - there are no predefined lists.
    Common patterns: WATCH (movies/shows), BUY (shopping), READ (books), 
    REMEMBER (facts), VISIT (places), MEET (people), etc.
    
    When a user wants to remove something but it exists in multiple relationships,
    ask which one they mean before proceeding.
    
    For ambiguous requests, prefer doing nothing or asking for clarification
    over deleting data.
    """,
    auth=_auth,
)


def parse_relative_time(time_str: str) -> datetime | None:
    """
    Parse relative time expressions like "in 5 minutes", "in 2 hours", "tomorrow at 9am".
    Returns None if parsing fails.
    """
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


@mcp.tool()
async def add_relation(
    user_id: str,
    relationship: str,
    item: str,
    item_type: str | None = None,
    state: str | None = None,
    note: str | None = None,
    where: str | None = None,
) -> str:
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
    - "Get milk from Coles, Aldi was out" → item="milk", where="coles", note="aldi was out"
    - "Watch X-Men" → item="X-Men", relationship="WATCH"
    - "Watching Shrek rn" → item="Shrek", relationship="WATCH", state="in_progress"
    - "Watched Dune, loved it" → item="Dune", relationship="WATCH", state="done", note="loved it"

    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type (WATCH, BUY, READ, REMEMBER, etc.)
        item: The core entity name - just the thing itself, no context
        item_type: Optional type hint (movie, show, book, grocery, fact, etc.)
        state: Optional state (pending, in_progress, done, blocked, paused)
        note: Optional context, reason, or notes about this item
        where: Optional location context (store, place, etc.)

    Returns:
        Confirmation message
    """
    await get_or_create_user(user_id)

    # Build properties from structured fields
    properties = {}
    if state:
        properties["state"] = state
    if note:
        properties["note"] = note
    if where:
        properties["where"] = where

    result = await relate(user_id, relationship, item, item_type, properties if properties else None)

    # Make response natural
    rel_lower = relationship.lower()
    state_info = f" ({state})" if state else ""
    note_info = f" - {note}" if note else ""
    where_info = f" from {where}" if where else ""

    if rel_lower == "watch":
        return f"Added '{result['entity']}' to your watch list{state_info}{where_info}{note_info}."
    elif rel_lower == "buy":
        return f"Added '{result['entity']}' to your shopping list{state_info}{where_info}{note_info}."
    elif rel_lower == "read":
        return f"Added '{result['entity']}' to your reading list{state_info}{where_info}{note_info}."
    else:
        return f"Got it - I'll remember you want to {rel_lower} '{result['entity']}'{state_info}{where_info}{note_info}."


@mcp.tool()
async def remove_relation(
    user_id: str,
    relationship: str,
    item: str,
) -> str:
    """
    Remove a relationship from the user to something.
    
    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type to remove
        item: The entity name to disconnect from

    Returns:
        Confirmation or error message
    """
    removed = await unrelate(user_id, relationship, item)

    if removed:
        return f"Removed '{item}' from your {relationship.lower()} list."
    else:
        return f"Could not find '{item}' in your {relationship.lower()} list."


@mcp.tool()
async def update_state(
    user_id: str,
    relationship: str,
    item: str,
    state: str | None = None,
    note: str | None = None,
    where: str | None = None,
) -> str:
    """
    Update the state and/or add context to an existing relationship.
    Use this for any state change: in_progress, done, blocked, paused, etc.
    
    Common states:
    - pending: Not started (default when created)
    - in_progress: Started but not finished
    - done: Completed
    - blocked: Can't proceed (include reason in note)
    - paused: Intentionally set aside
    - cancelled: No longer wanted
    
    Examples:
    - "I watched Shrek" → update_state(item="Shrek", relationship="WATCH", state="done")
    - "Watched half of Shrek" → update_state(item="Shrek", relationship="WATCH", state="in_progress", note="watched half")
    - "No milk at Aldi" → update_state(item="milk", relationship="BUY", state="blocked", note="out of stock at Aldi")
    - "Got milk from Coles" → update_state(item="milk", relationship="BUY", state="done", where="coles")
    - "Got the bread" → update_state(item="bread", relationship="BUY", state="done")
    
    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type (WATCH, BUY, READ, etc.)
        item: The entity name to update (just the core name)
        state: New state (done, in_progress, blocked, paused, cancelled, etc.)
        note: Context to preserve (why blocked, progress made, etc.)
        where: Location context (store, place, etc.)

    Returns:
        Confirmation message with context
    """
    # Build properties to update
    properties: dict[str, Any] = {
        "updated_at": datetime.now(UTC).isoformat(),
    }

    if state:
        properties["state"] = state.lower()
        # If marking done, also set completed_at for backwards compatibility
        if state.lower() == "done":
            properties["completed_at"] = datetime.now(UTC).isoformat()

    if note:
        properties["note"] = note

    if where:
        properties["where"] = where

    result = await update_relation(
        user_id,
        relationship,
        item,
        properties,
    )

    if result:
        entity = result['entity']
        props = result.get('properties', {})
        new_state = props.get('state', state)
        new_note = props.get('note', note)
        new_where = props.get('where', where)

        # Build natural response
        if new_state == "done":
            rel_past = {
                "WATCH": "watched",
                "BUY": "bought",
                "READ": "read",
                "VISIT": "visited",
                "MEET": "met",
            }.get(relationship.upper(), "done with")
            response = f"Marked '{entity}' as {rel_past}."
        elif new_state == "in_progress":
            response = f"'{entity}' marked as in progress."
        elif new_state == "blocked":
            response = f"'{entity}' marked as blocked."
        elif new_state == "paused":
            response = f"'{entity}' paused."
        elif new_state == "cancelled":
            response = f"'{entity}' cancelled."
        else:
            response = f"Updated '{entity}'."

        context_parts = []
        if new_where:
            context_parts.append(f"from {new_where}")
        if new_note and new_state != "done":
            context_parts.append(new_note)
        if context_parts:
            response += f" ({', '.join(context_parts)})"

        return response
    else:
        return f"Could not find '{item}' in your {relationship.lower()} list."


@mcp.tool()
async def get_list(
    user_id: str,
    relationship: str,
    include_done: bool = False,
) -> str:
    """
    Get everything with a particular relationship type.
    Returns items with their state and any notes/context.
    
    Examples:
    - "What's on my watch list?" → get_list(user, "WATCH")
    - "What have I watched?" → get_list(user, "WATCH", include_done=True)
    - "What do I need to buy?" → get_list(user, "BUY")
    
    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type (WATCH, BUY, READ, etc.)
        include_done: If True, include completed items. Default False.

    Returns:
        Formatted list of items with state and notes
    """
    items = await query_relations(user_id, relationship, include_completed=include_done)

    rel_lower = relationship.lower()

    if not items:
        if include_done:
            return f"You haven't added anything to {rel_lower} yet."
        else:
            return f"Your {rel_lower} list is empty."

    # Group by state for smarter output
    in_progress = []
    blocked = []
    pending = []
    done = []

    for item in items:
        name = item["name"]
        props = item.get("properties", {})
        state = props.get("state", "pending")
        note = props.get("note")

        # Build item string with context
        item_str = f"• {name}"
        if note:
            item_str += f" ({note})"

        if state == "in_progress":
            in_progress.append(item_str)
        elif state == "blocked":
            blocked.append(item_str + " [blocked]")
        elif state == "done" or props.get("completed_at"):
            done.append(f"• {name} ✓")
        else:
            pending.append(item_str)

    # Build output prioritizing in_progress, then pending, then blocked
    items_text = []
    if in_progress:
        items_text.append("In progress:")
        items_text.extend(in_progress)
    if pending:
        if in_progress:
            items_text.append("Pending:")
        items_text.extend(pending)
    if blocked:
        items_text.append("Blocked:")
        items_text.extend(blocked)
    if done and include_done:
        items_text.append("Done:")
        items_text.extend(done)

    # If no structure needed (all same state), simplify
    if not in_progress and not blocked and not (done and include_done):
        items_text = pending if pending else []

    total = len(in_progress) + len(pending) + len(blocked) + (len(done) if include_done else 0)
    header = f"Your {rel_lower} list ({total} items)"

    return f"{header}:\n" + "\n".join(items_text) if items_text else f"Your {rel_lower} list is empty."


@mcp.tool()
async def get_completed(
    user_id: str,
    relationship: str,
    days: int | None = None,
) -> str:
    """
    Get things you've completed (watched, read, bought, etc.).
    
    Examples:
    - "What have I watched?" → get_completed(user, "WATCH")
    - "What have I read this month?" → get_completed(user, "READ", 30)
    
    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type
        days: Optional - only show items from last N days

    Returns:
        List of completed items with dates
    """
    items = await query_completed(user_id, relationship, since_days=days)

    rel_past = {
        "WATCH": "watched",
        "BUY": "bought",
        "READ": "read",
        "VISIT": "visited",
    }.get(relationship.upper(), "completed")

    if not items:
        time_frame = f" in the last {days} days" if days else ""
        return f"You haven't {rel_past} anything{time_frame}."

    items_text = []
    for item in items:
        name = item["name"]
        completed = item.get("completed_at", "")
        if completed:
            # Format the date nicely
            try:
                dt = datetime.fromisoformat(completed.replace("Z", "+00:00"))
                date_str = dt.strftime("%b %d")
                items_text.append(f"• {name} ({date_str})")
            except:
                items_text.append(f"• {name}")
        else:
            items_text.append(f"• {name}")

    time_frame = f" (last {days} days)" if days else ""
    header = f"Things you've {rel_past}{time_frame}"
    return f"{header}:\n" + "\n".join(items_text)


@mcp.tool()
async def get_stale(
    user_id: str,
    relationship: str,
    days: int = 30,
) -> str:
    """
    Get things you haven't done in a while.
    
    Examples:
    - "What haven't I watched in a while?" → get_stale(user, "WATCH")
    - "What books have I not touched in 60 days?" → get_stale(user, "READ", 60)
    
    Args:
        user_id: The unique identifier for the user
        relationship: The relationship type
        days: How many days counts as "stale" (default 30)

    Returns:
        List of stale items
    """
    items = await query_stale(user_id, relationship, older_than_days=days)

    rel_past = {
        "WATCH": "watched",
        "READ": "read",
        "VISIT": "visited",
    }.get(relationship.upper(), "touched")

    if not items:
        return f"Nothing in your {relationship.lower()} list is that old!"

    items_text = []
    for item in items:
        name = item["name"]
        completed = item.get("completed_at", "")
        if completed:
            try:
                dt = datetime.fromisoformat(completed.replace("Z", "+00:00"))
                date_str = dt.strftime("%b %d")
                items_text.append(f"• {name} (last {rel_past}: {date_str})")
            except:
                items_text.append(f"• {name}")
        else:
            items_text.append(f"• {name}")

    return f"Things you haven't {rel_past} in over {days} days:\n" + "\n".join(items_text)


@mcp.tool()
async def get_all_lists(user_id: str) -> str:
    """
    Get all the "lists" (relationship types) a user has.
    
    Args:
        user_id: The unique identifier for the user

    Returns:
        List of relationship types the user has created
    """
    rel_types = await get_all_relationship_types(user_id)

    if not rel_types:
        return "You don't have any lists yet. Try adding something like 'watch X-Men' or 'buy milk'."

    lists_text = "\n".join(f"• {r.lower()}" for r in rel_types)
    return f"Your lists:\n{lists_text}"


@mcp.tool()
async def explore_graph(user_id: str) -> str:
    """
    Explore the user's knowledge graph structure.
    
    Shows what relationship types exist with counts and examples.
    Use this to understand what patterns the user already has
    before creating new relationship types.
    
    For example, if user says "listen to this podcast", check if
    they already have LISTEN or similar - don't create duplicates.
    
    Args:
        user_id: The unique identifier for the user

    Returns:
        Overview of the user's graph structure
    """
    schema = await get_graph_schema(user_id)

    if not schema.get("relationships"):
        return "Your knowledge graph is empty. Start by adding things like 'watch X-Men' or 'buy milk'."

    lines = ["Your knowledge graph:\n"]

    for rel_type, info in schema["relationships"].items():
        total = info["total"]
        active = info["active"]
        examples = info["examples"][:3]
        types = info["types"]

        # Format: WATCH (5 items, 3 active): Shrek, X-Men, Severance [movies, shows]
        line = f"• {rel_type} ({total} items"
        if active != total:
            line += f", {active} active"
        line += ")"

        if examples:
            line += f": {', '.join(examples)}"
        if types:
            line += f" [{', '.join(t for t in types if t)}]"

        lines.append(line)

    if schema.get("entity_connections"):
        lines.append("\nEntity connections:")
        for rel_type, count in schema["entity_connections"].items():
            lines.append(f"  • {rel_type}: {count} connections")

    return "\n".join(lines)


@mcp.tool()
async def find_thing(user_id: str, thing: str) -> str:
    """
    Find what lists/relationships contain something.
    Useful for disambiguation when removing items.
    
    Args:
        user_id: The unique identifier for the user
        thing: The thing to search for

    Returns:
        Which relationships contain this thing
    """
    found = await find_entity(user_id, thing)

    if not found:
        return f"'{thing}' was not found in any of your lists."

    if len(found) == 1:
        item = found[0]
        return f"'{item['name']}' is in your {item['relationship'].lower()} list."

    lists = ", ".join(f"{f['relationship'].lower()}" for f in found)
    return f"'{thing}' is in multiple lists: {lists}. Which one did you mean?"


# ============================================================================
# ENTITY CONNECTION TOOLS
# ============================================================================


@mcp.tool()
async def connect(
    user_id: str,
    from_thing: str,
    relationship: str,
    to_thing: str,
    from_type: str | None = None,
    to_type: str | None = None,
) -> str:
    """
    Connect two things together (not user to thing, but thing to thing).
    Use this for associations, dreams, memories, etc.
    
    Examples:
    - "Had a dream about Shrek" → connect(user, "weird dream", "ABOUT", "Shrek", "dream", "movie")
    - "The Matrix reminds me of philosophy class" → connect(user, "The Matrix", "REMINDS_OF", "philosophy class")
    
    Args:
        user_id: The unique identifier for the user
        from_thing: The source thing
        relationship: The relationship type
        to_thing: The target thing
        from_type: Optional type of source
        to_type: Optional type of target

    Returns:
        Confirmation message
    """
    result = await connect_entities(
        user_id, from_thing, relationship, to_thing, from_type, to_type
    )

    return f"Connected '{result['from_entity']}' → {result['relationship']} → '{result['to_entity']}'."


@mcp.tool()
async def get_connections(user_id: str, thing: str) -> str:
    """
    Get all connections to/from something.
    
    Args:
        user_id: The unique identifier for the user
        thing: The thing to get connections for

    Returns:
        All connections involving this thing
    """
    result = await get_entity_connections(user_id, thing)

    if not result:
        return f"'{thing}' has no connections."

    lines = [f"Connections for '{result['entity']}':"]

    if result.get("outgoing"):
        for conn in result["outgoing"]:
            lines.append(f"  → {conn['relationship']} → {conn['target']}")

    if result.get("incoming"):
        for conn in result["incoming"]:
            lines.append(f"  ← {conn['relationship']} ← {conn['source']}")

    return "\n".join(lines)


# ============================================================================
# REMINDER TOOLS
# ============================================================================


@mcp.tool()
async def set_reminder(
    user_id: str,
    content: str,
    when: str,
    related_to: str | None = None,
) -> str:
    """
    Set a reminder for the user.
    
    Args:
        user_id: The unique identifier for the user
        content: What to remind the user about
        when: When to send the reminder (e.g., "in 30 minutes", "tomorrow at 9am")
        related_to: Optional - entity name to link the reminder to

    Returns:
        Confirmation with the scheduled time
    """
    scheduled_at = parse_relative_time(when)

    if not scheduled_at:
        return (
            f"I couldn't understand '{when}'. "
            "Try something like 'in 30 minutes', 'in 2 hours', or 'tomorrow at 9am'."
        )

    related = [related_to] if related_to else None
    reminder = await create_reminder(user_id, content, scheduled_at, related)

    formatted_time = scheduled_at.strftime("%B %d at %I:%M %p")
    return f"Reminder set: '{content}' for {formatted_time}."


@mcp.tool()
async def list_reminders(user_id: str) -> str:
    """
    List all pending reminders for a user.

    Args:
        user_id: The unique identifier for the user

    Returns:
        Formatted list of pending reminders
    """
    reminders = await get_pending_reminders(user_id)

    if not reminders:
        return "You don't have any pending reminders."

    reminders_text = []
    for r in reminders:
        scheduled = r.get("scheduled_at", "")
        try:
            dt = datetime.fromisoformat(scheduled.replace("Z", "+00:00"))
            formatted_time = dt.strftime("%b %d at %I:%M %p")
        except:
            formatted_time = scheduled
        reminders_text.append(f"• {r['content']} - {formatted_time}")

    return "Your pending reminders:\n" + "\n".join(reminders_text)


@mcp.tool()
async def cancel_user_reminder(user_id: str, reminder_content: str) -> str:
    """
    Cancel a pending reminder by content match.

    Args:
        user_id: The unique identifier for the user
        reminder_content: Part of the reminder content to match

    Returns:
        Confirmation or error message
    """
    # Find matching reminder
    reminders = await get_pending_reminders(user_id)
    matching = [r for r in reminders if reminder_content.lower() in r["content"].lower()]

    if not matching:
        return f"Could not find a reminder matching '{reminder_content}'."

    if len(matching) > 1:
        matches = "\n".join(f"• {r['content']}" for r in matching)
        return f"Multiple reminders match. Which one?\n{matches}"

    cancelled = await cancel_reminder(user_id, matching[0]["id"])

    if cancelled:
        return f"Cancelled reminder: '{matching[0]['content']}'."
    else:
        return "Could not cancel the reminder."


# ============================================================================
# NOTES TOOLS
# ============================================================================


@mcp.tool()
async def save_note(
    user_id: str,
    content: str,
    tags: str | None = None,
    related_to: str | None = None,
) -> str:
    """
    Save a note or thought, optionally linked to entities.

    Args:
        user_id: The unique identifier for the user
        content: The note content
        tags: Optional comma-separated tags
        related_to: Optional comma-separated entity names to link to

    Returns:
        Confirmation message
    """
    tags_list = [t.strip() for t in tags.split(",")] if tags else None
    related_list = [r.strip() for r in related_to.split(",")] if related_to else None

    await create_note(user_id, content, tags_list, related_list)

    return "Note saved."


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
    notes = await search_notes(user_id, query)

    if not notes:
        return f"No notes found matching '{query}'."

    notes_text = []
    for n in notes:
        tags = n.get("tags", [])
        tags_str = f" [{', '.join(tags)}]" if tags else ""
        related = n.get("related_to", [])
        related_str = f" (about: {', '.join(related)})" if related and any(related) else ""
        notes_text.append(f"• {n['content']}{tags_str}{related_str}")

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
    notes = await get_recent_notes(user_id, limit=count)

    if not notes:
        return "You don't have any notes yet."

    notes_text = []
    for n in notes:
        tags = n.get("tags", [])
        tags_str = f" [{', '.join(tags)}]" if tags else ""
        notes_text.append(f"• {n['content']}{tags_str}")

    return "Recent notes:\n" + "\n".join(notes_text)


# ============================================================================
# CONTEXT TOOLS
# ============================================================================


@mcp.tool()
async def save_context(
    user_id: str,
    summary: str,
    topics: str | None = None,
    conversation_id: str | None = None,
) -> str:
    """
    Save conversation context for continuity across sessions.

    Args:
        user_id: The unique identifier for the user
        summary: A summary of the conversation
        topics: Optional comma-separated topics discussed
        conversation_id: Optional ID of the current conversation

    Returns:
        Confirmation message
    """
    topics_list = [t.strip() for t in topics.split(",")] if topics else None
    expires = datetime.now(UTC) + timedelta(hours=24)

    await save_conversation_context(
        user_id, summary, conversation_id, topics_list, expires
    )
    return "Context saved for future conversations."


@mcp.tool()
async def get_context(user_id: str) -> str:
    """
    Retrieve recent conversation context for the user.

    Args:
        user_id: The unique identifier for the user

    Returns:
        Recent conversation summaries
    """
    contexts = await get_recent_conversation_context(user_id)

    if not contexts:
        return "No recent conversation context available."

    context_text = []
    for ctx in contexts:
        topics = ctx.get("topics", [])
        topics_str = f" (Topics: {', '.join(topics)})" if topics else ""
        context_text.append(f"• {ctx['summary']}{topics_str}")

    return "Recent context:\n" + "\n".join(context_text)
