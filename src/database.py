"""
Neo4j graph database layer for personal knowledge management.

This module provides a flexible graph-based data model where:
- Users connect to Entities via typed relationships (WATCH, BUY, REMEMBER, etc.)
- Relationships carry properties (added_at, completed_at, etc.)
- Entities can connect to other entities (dreams ABOUT movies, etc.)
- Reminders are first-class nodes for scheduler integration

The schema is intentionally flexible - new relationship types emerge organically
from user intent rather than being predefined.
"""

import logging
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from neo4j import AsyncDriver, AsyncGraphDatabase, AsyncSession

from .config import settings

logger = logging.getLogger(__name__)


class ReminderStatus(str, Enum):
    """Status of a reminder."""
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    CANCELLED = "cancelled"


# Global driver instance
_driver: AsyncDriver | None = None


async def get_driver() -> AsyncDriver:
    """Get or create the Neo4j driver instance."""
    global _driver
    if _driver is None:
        _driver = AsyncGraphDatabase.driver(
            settings.neo4j_uri,
            auth=(settings.neo4j_username, settings.neo4j_password),
        )
    return _driver


async def close_driver():
    """Close the Neo4j driver."""
    global _driver
    if _driver is not None:
        await _driver.close()
        _driver = None


async def get_session() -> AsyncSession:
    """Get a new database session."""
    driver = await get_driver()
    return driver.session(database=settings.neo4j_database)


async def init_db():
    """Initialize the database with constraints and indexes."""
    driver = await get_driver()
    async with driver.session(database=settings.neo4j_database) as session:
        # Create constraints for unique identifiers
        await session.run(
            "CREATE CONSTRAINT user_external_id IF NOT EXISTS "
            "FOR (u:User) REQUIRE u.external_id IS UNIQUE"
        )
        await session.run(
            "CREATE CONSTRAINT entity_id IF NOT EXISTS "
            "FOR (e:Entity) REQUIRE e.id IS UNIQUE"
        )
        await session.run(
            "CREATE CONSTRAINT reminder_id IF NOT EXISTS "
            "FOR (r:Reminder) REQUIRE r.id IS UNIQUE"
        )

        # Create indexes for common queries
        await session.run(
            "CREATE INDEX entity_name IF NOT EXISTS FOR (e:Entity) ON (e.name)"
        )
        await session.run(
            "CREATE INDEX reminder_status IF NOT EXISTS FOR (r:Reminder) ON (r.status)"
        )
        await session.run(
            "CREATE INDEX reminder_scheduled IF NOT EXISTS FOR (r:Reminder) ON (r.scheduled_at)"
        )

        logger.info("Neo4j database initialized with constraints and indexes")


# =============================================================================
# USER OPERATIONS
# =============================================================================


async def get_or_create_user(external_id: str) -> dict[str, Any]:
    """Get an existing user or create a new one."""
    async with await get_session() as session:
        result = await session.run(
            """
            MERGE (u:User {external_id: $external_id})
            ON CREATE SET u.created_at = datetime()
            RETURN u {.*} as user
            """,
            external_id=external_id,
        )
        record = await result.single()
        return record["user"]


async def update_user(external_id: str, **properties) -> dict[str, Any]:
    """Update user properties."""
    async with await get_session() as session:
        # Build dynamic SET clause
        set_clause = ", ".join(f"u.{k} = ${k}" for k in properties.keys())
        result = await session.run(
            f"""
            MATCH (u:User {{external_id: $external_id}})
            SET {set_clause}
            RETURN u {{.*}} as user
            """,
            external_id=external_id,
            **properties,
        )
        record = await result.single()
        return record["user"] if record else None


# =============================================================================
# GRAPH OPERATIONS - The core flexible relationship model
# =============================================================================


async def relate(
    user_external_id: str,
    relationship: str,
    target_name: str,
    target_type: str | None = None,
    properties: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Create a relationship from user to an entity.
    
    This is the core operation for "add X to my Y list" style commands.
    The relationship type becomes the "list" (WATCH, BUY, READ, etc.)
    
    Args:
        user_external_id: The user's external ID
        relationship: The relationship type (e.g., "WATCH", "BUY", "REMEMBER")
        target_name: The name of the entity (should be the core item, not context)
        target_type: Optional type hint for the entity (movie, show, item, etc.)
        properties: Optional properties to set on the relationship, including:
            - state: pending, in_progress, done, blocked, etc.
            - note: Context like "from coles", "aldi was out", etc.
            - where: Location context
    
    Returns:
        Dict with the created relationship info
    """
    props = properties or {}
    props["added_at"] = datetime.now(UTC).isoformat()
    props.setdefault("state", "pending")  # Default state

    # Normalize relationship type
    rel_type = normalize_relationship(relationship)

    async with await get_session() as session:
        # Build properties string for Cypher
        prop_assignments = ", ".join(f"r.{k} = ${k}" for k in props.keys())

        query = f"""
        MERGE (u:User {{external_id: $user_external_id}})
        MERGE (e:Entity {{name: $target_name}})
        ON CREATE SET e.id = randomUUID(), e.created_at = datetime()
        {"SET e.type = $target_type" if target_type else ""}
        MERGE (u)-[r:{rel_type}]->(e)
        SET {prop_assignments}
        RETURN e.name as entity, type(r) as relationship, properties(r) as properties
        """

        result = await session.run(
            query,
            user_external_id=user_external_id,
            target_name=target_name.lower().strip(),
            target_type=target_type,
            **props,
        )
        record = await result.single()
        return {
            "entity": record["entity"],
            "relationship": record["relationship"],
            "properties": record["properties"],
        }


async def unrelate(
    user_external_id: str,
    relationship: str,
    target_name: str,
) -> bool:
    """
    Remove a relationship from user to an entity.
    
    Args:
        user_external_id: The user's external ID
        relationship: The relationship type to remove
        target_name: The name of the entity
    
    Returns:
        True if relationship was found and removed
    """
    rel_type = normalize_relationship(relationship)

    async with await get_session() as session:
        result = await session.run(
            f"""
            MATCH (u:User {{external_id: $user_external_id}})-[r:{rel_type}]->(e:Entity {{name: $target_name}})
            DELETE r
            RETURN count(r) as deleted
            """,
            user_external_id=user_external_id,
            target_name=target_name.lower().strip(),
        )
        record = await result.single()
        return record["deleted"] > 0


async def update_relation(
    user_external_id: str,
    relationship: str,
    target_name: str,
    properties: dict[str, Any],
) -> dict[str, Any] | None:
    """
    Update properties on an existing relationship.
    
    Use this for marking things as done, adding timestamps, etc.
    E.g., "I watched Shrek" -> update_relation(user, "WATCH", "Shrek", {watched_at: now})
    
    Args:
        user_external_id: The user's external ID
        relationship: The relationship type
        target_name: The name of the entity
        properties: Properties to update on the relationship
    
    Returns:
        Updated relationship info, or None if not found
    """
    rel_type = normalize_relationship(relationship)

    async with await get_session() as session:
        prop_assignments = ", ".join(f"r.{k} = ${k}" for k in properties.keys())

        result = await session.run(
            f"""
            MATCH (u:User {{external_id: $user_external_id}})-[r:{rel_type}]->(e:Entity {{name: $target_name}})
            SET {prop_assignments}
            RETURN e.name as entity, type(r) as relationship, properties(r) as properties
            """,
            user_external_id=user_external_id,
            target_name=target_name.lower().strip(),
            **properties,
        )
        record = await result.single()
        if record:
            return {
                "entity": record["entity"],
                "relationship": record["relationship"],
                "properties": record["properties"],
            }
        return None


async def query_relations(
    user_external_id: str,
    relationship: str,
    filters: dict[str, Any] | None = None,
    include_completed: bool = False,
) -> list[dict[str, Any]]:
    """
    Query entities connected to user via a relationship type.
    
    This is the core operation for "what's on my X list" queries.
    
    Args:
        user_external_id: The user's external ID
        relationship: The relationship type to query (e.g., "WATCH")
        filters: Optional filters (e.g., {"state": "blocked"})
        include_completed: If False, excludes items with state='done' or completed_at set
    
    Returns:
        List of entities with their relationship properties (including state, note, etc.)
    """
    rel_type = normalize_relationship(relationship)
    filters = filters or {}

    async with await get_session() as session:
        # Build WHERE clauses
        where_clauses = []
        if not include_completed:
            # Exclude done items: state != 'done' AND (state IS NULL implies check completed_at)
            where_clauses.append(
                "(r.state IS NULL OR r.state <> 'done') AND r.completed_at IS NULL"
            )

        for key, value in filters.items():
            if value is None:
                where_clauses.append(f"r.{key} IS NULL")
            else:
                where_clauses.append(f"r.{key} = ${key}")

        where_clause = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        result = await session.run(
            f"""
            MATCH (u:User {{external_id: $user_external_id}})-[r:{rel_type}]->(e:Entity)
            {where_clause}
            RETURN e.name as name, e.type as type, properties(r) as properties
            ORDER BY 
                CASE r.state 
                    WHEN 'in_progress' THEN 0 
                    WHEN 'blocked' THEN 2 
                    ELSE 1 
                END,
                r.added_at DESC
            """,
            user_external_id=user_external_id,
            **{k: v for k, v in filters.items() if v is not None},
        )
        records = await result.data()
        return records


async def query_completed(
    user_external_id: str,
    relationship: str,
    since_days: int | None = None,
) -> list[dict[str, Any]]:
    """
    Query completed items (e.g., things watched, bought, read).
    
    Args:
        user_external_id: The user's external ID
        relationship: The relationship type
        since_days: Optional - only return items completed in last N days
    
    Returns:
        List of completed entities with timestamps
    """
    rel_type = normalize_relationship(relationship)

    async with await get_session() as session:
        time_filter = ""
        if since_days:
            time_filter = f"AND r.completed_at > datetime() - duration('P{since_days}D')"

        result = await session.run(
            f"""
            MATCH (u:User {{external_id: $user_external_id}})-[r:{rel_type}]->(e:Entity)
            WHERE r.completed_at IS NOT NULL {time_filter}
            RETURN e.name as name, e.type as type, r.completed_at as completed_at, properties(r) as properties
            ORDER BY r.completed_at DESC
            """,
            user_external_id=user_external_id,
        )
        records = await result.data()
        return records


async def query_stale(
    user_external_id: str,
    relationship: str,
    older_than_days: int = 30,
) -> list[dict[str, Any]]:
    """
    Query items completed a while ago (for "what haven't I X in a while?").
    
    Args:
        user_external_id: The user's external ID
        relationship: The relationship type
        older_than_days: Return items completed more than N days ago
    
    Returns:
        List of stale completed entities
    """
    rel_type = normalize_relationship(relationship)

    async with await get_session() as session:
        result = await session.run(
            f"""
            MATCH (u:User {{external_id: $user_external_id}})-[r:{rel_type}]->(e:Entity)
            WHERE r.completed_at IS NOT NULL 
              AND r.completed_at < datetime() - duration('P{older_than_days}D')
            RETURN e.name as name, e.type as type, r.completed_at as completed_at
            ORDER BY r.completed_at ASC
            """,
            user_external_id=user_external_id,
        )
        records = await result.data()
        return records


async def get_all_relationship_types(user_external_id: str) -> list[str]:
    """Get all relationship types a user has (their "lists")."""
    async with await get_session() as session:
        result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})-[r]->(e:Entity)
            RETURN DISTINCT type(r) as relationship
            ORDER BY relationship
            """,
            user_external_id=user_external_id,
        )
        records = await result.data()
        return [r["relationship"] for r in records]


async def get_graph_schema(user_external_id: str) -> dict[str, Any]:
    """
    Get a rich view of the user's graph structure.
    
    Returns relationship types with counts and example entities,
    helping the LLM understand what patterns already exist.
    
    Returns:
        Dict with relationships and their details
    """
    async with await get_session() as session:
        # Get relationship types with counts and examples
        result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})-[r]->(e:Entity)
            WITH type(r) as rel_type, e.name as entity, e.type as entity_type, r.state as state
            WITH rel_type, 
                 collect(DISTINCT entity)[0..3] as examples,
                 collect(DISTINCT entity_type)[0..2] as types,
                 count(*) as total,
                 sum(CASE WHEN state = 'done' OR state IS NULL THEN 0 ELSE 1 END) as active
            RETURN rel_type, examples, types, total, active
            ORDER BY total DESC
            """,
            user_external_id=user_external_id,
        )
        relationships = {}
        async for record in result:
            relationships[record["rel_type"]] = {
                "total": record["total"],
                "active": record["active"],
                "examples": [e for e in record["examples"] if e],
                "types": [t for t in record["types"] if t],
            }

        # Get entity-to-entity connections
        connections_result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})
            MATCH (u)-[:OWNS|NOTED]->(from:Entity)-[r]->(to:Entity)
            RETURN DISTINCT type(r) as rel_type, count(*) as count
            ORDER BY count DESC
            LIMIT 5
            """,
            user_external_id=user_external_id,
        )
        entity_connections = {}
        async for record in connections_result:
            entity_connections[record["rel_type"]] = record["count"]

        return {
            "relationships": relationships,
            "entity_connections": entity_connections,
        }


def normalize_relationship(relationship: str) -> str:
    """
    Minimal normalization for relationship types.
    
    Just uppercases and cleans the string.
    The LLM is responsible for choosing the right relationship type
    based on context and existing patterns (via explore_graph).
    
    The LLM should:
    - Use tense to infer state ("listened" → use LISTEN + state:done)
    - Check existing patterns before creating new types
    - Choose base verb form for relationship type (LISTEN, not LISTENED)
    """
    return relationship.upper().strip().replace(" ", "_")


async def find_entity(
    user_external_id: str,
    entity_name: str,
) -> list[dict[str, Any]]:
    """
    Find what relationships exist for an entity.
    Useful for disambiguation ("remove X" - from which list?).
    
    Args:
        user_external_id: The user's external ID
        entity_name: The entity name to search for
    
    Returns:
        List of relationships to this entity
    """
    async with await get_session() as session:
        result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})-[r]->(e:Entity)
            WHERE toLower(e.name) CONTAINS toLower($entity_name)
            RETURN e.name as name, type(r) as relationship, properties(r) as properties
            """,
            user_external_id=user_external_id,
            entity_name=entity_name.strip(),
        )
        records = await result.data()
        return records


# =============================================================================
# ENTITY-TO-ENTITY CONNECTIONS (dreams, notes, associations)
# =============================================================================


async def connect_entities(
    user_external_id: str,
    from_entity: str,
    relationship: str,
    to_entity: str,
    from_type: str | None = None,
    to_type: str | None = None,
    properties: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """
    Connect two entities together (e.g., a dream ABOUT a movie).
    Also ensures the user is connected to the source entity.
    
    Args:
        user_external_id: The user's external ID (for ownership)
        from_entity: Source entity name
        relationship: Relationship type
        to_entity: Target entity name
        from_type: Optional type for source entity
        to_type: Optional type for target entity
        properties: Optional properties on the relationship
    
    Returns:
        Info about the created connection
    """
    props = properties or {}
    props["created_at"] = datetime.now(UTC).isoformat()
    rel_type = normalize_relationship(relationship)

    async with await get_session() as session:
        prop_assignments = ", ".join(f"r.{k} = ${k}" for k in props.keys())

        result = await session.run(
            f"""
            MERGE (u:User {{external_id: $user_external_id}})
            MERGE (from:Entity {{name: $from_entity}})
            ON CREATE SET from.id = randomUUID(), from.created_at = datetime()
            {"SET from.type = $from_type" if from_type else ""}
            MERGE (to:Entity {{name: $to_entity}})
            ON CREATE SET to.id = randomUUID(), to.created_at = datetime()
            {"SET to.type = $to_type" if to_type else ""}
            MERGE (u)-[:OWNS]->(from)
            MERGE (from)-[r:{rel_type}]->(to)
            SET {prop_assignments}
            RETURN from.name as from_entity, type(r) as relationship, to.name as to_entity
            """,
            user_external_id=user_external_id,
            from_entity=from_entity.lower().strip(),
            to_entity=to_entity.lower().strip(),
            from_type=from_type,
            to_type=to_type,
            **props,
        )
        record = await result.single()
        return dict(record)


async def get_entity_connections(
    user_external_id: str,
    entity_name: str,
) -> list[dict[str, Any]]:
    """Get all connections from/to an entity."""
    async with await get_session() as session:
        result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})
            MATCH (e:Entity {name: $entity_name})
            WHERE (u)-[:OWNS]->(e) OR (u)-[]->(e)
            OPTIONAL MATCH (e)-[r]->(other:Entity)
            OPTIONAL MATCH (other2:Entity)-[r2]->(e)
            RETURN 
                e.name as entity,
                collect(DISTINCT {relationship: type(r), target: other.name}) as outgoing,
                collect(DISTINCT {relationship: type(r2), source: other2.name}) as incoming
            """,
            user_external_id=user_external_id,
            entity_name=entity_name.lower().strip(),
        )
        record = await result.single()
        if record:
            return {
                "entity": record["entity"],
                "outgoing": [c for c in record["outgoing"] if c["target"]],
                "incoming": [c for c in record["incoming"] if c["source"]],
            }
        return None


# =============================================================================
# NOTES (Freeform thoughts, optionally connected to entities)
# =============================================================================


async def create_note(
    user_external_id: str,
    content: str,
    tags: list[str] | None = None,
    related_to: list[str] | None = None,
) -> dict[str, Any]:
    """
    Create a freeform note, optionally linked to entities.
    
    Args:
        user_external_id: The user's external ID
        content: The note content
        tags: Optional tags for the note
        related_to: Optional list of entity names to link to
    
    Returns:
        The created note info
    """
    async with await get_session() as session:
        # Create the note
        result = await session.run(
            """
            MERGE (u:User {external_id: $user_external_id})
            CREATE (n:Note {
                id: randomUUID(),
                content: $content,
                tags: $tags,
                created_at: datetime()
            })
            CREATE (u)-[:NOTED]->(n)
            RETURN n {.*, id: n.id} as note
            """,
            user_external_id=user_external_id,
            content=content,
            tags=tags or [],
        )
        record = await result.single()
        note = record["note"]

        # Link to entities if specified
        if related_to:
            for entity_name in related_to:
                await session.run(
                    """
                    MATCH (n:Note {id: $note_id})
                    MERGE (e:Entity {name: $entity_name})
                    ON CREATE SET e.id = randomUUID(), e.created_at = datetime()
                    MERGE (n)-[:ABOUT]->(e)
                    """,
                    note_id=note["id"],
                    entity_name=entity_name.lower().strip(),
                )

        return note


async def search_notes(
    user_external_id: str,
    query: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """Search notes by content or tags."""
    async with await get_session() as session:
        result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})-[:NOTED]->(n:Note)
            WHERE toLower(n.content) CONTAINS toLower($query)
               OR any(tag IN n.tags WHERE toLower(tag) CONTAINS toLower($query))
            OPTIONAL MATCH (n)-[:ABOUT]->(e:Entity)
            RETURN n {.*, related_to: collect(e.name)} as note
            ORDER BY n.created_at DESC
            LIMIT $limit
            """,
            user_external_id=user_external_id,
            query=query,
            limit=limit,
        )
        records = await result.data()
        return [r["note"] for r in records]


async def get_recent_notes(
    user_external_id: str,
    limit: int = 5,
) -> list[dict[str, Any]]:
    """Get the most recent notes."""
    async with await get_session() as session:
        result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})-[:NOTED]->(n:Note)
            OPTIONAL MATCH (n)-[:ABOUT]->(e:Entity)
            RETURN n {.*, related_to: collect(e.name)} as note
            ORDER BY n.created_at DESC
            LIMIT $limit
            """,
            user_external_id=user_external_id,
            limit=limit,
        )
        records = await result.data()
        return [r["note"] for r in records]


# =============================================================================
# REMINDERS (First-class nodes for scheduler integration)
# =============================================================================


async def create_reminder(
    user_external_id: str,
    content: str,
    scheduled_at: datetime,
    related_to: list[str] | None = None,
) -> dict[str, Any]:
    """Create a reminder."""
    async with await get_session() as session:
        result = await session.run(
            """
            MERGE (u:User {external_id: $user_external_id})
            CREATE (r:Reminder {
                id: randomUUID(),
                content: $content,
                scheduled_at: datetime($scheduled_at),
                status: $status,
                retry_count: 0,
                created_at: datetime()
            })
            CREATE (u)-[:HAS_REMINDER]->(r)
            RETURN r {.*, id: r.id} as reminder, u.external_id as user_external_id
            """,
            user_external_id=user_external_id,
            content=content,
            scheduled_at=scheduled_at.isoformat(),
            status=ReminderStatus.PENDING.value,
        )
        record = await result.single()
        reminder = record["reminder"]

        # Link to entities if specified
        if related_to:
            for entity_name in related_to:
                await session.run(
                    """
                    MATCH (r:Reminder {id: $reminder_id})
                    MERGE (e:Entity {name: $entity_name})
                    ON CREATE SET e.id = randomUUID(), e.created_at = datetime()
                    MERGE (r)-[:ABOUT]->(e)
                    """,
                    reminder_id=reminder["id"],
                    entity_name=entity_name.lower().strip(),
                )

        return reminder


async def get_pending_reminders(user_external_id: str) -> list[dict[str, Any]]:
    """Get all pending reminders for a user."""
    async with await get_session() as session:
        result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})-[:HAS_REMINDER]->(r:Reminder)
            WHERE r.status = $status
            RETURN r {.*, id: r.id} as reminder
            ORDER BY r.scheduled_at
            """,
            user_external_id=user_external_id,
            status=ReminderStatus.PENDING.value,
        )
        records = await result.data()
        return [r["reminder"] for r in records]


async def get_due_reminders() -> list[dict[str, Any]]:
    """Get all reminders that are due (scheduled_at <= now and pending)."""
    async with await get_session() as session:
        result = await session.run(
            """
            MATCH (u:User)-[:HAS_REMINDER]->(r:Reminder)
            WHERE r.status = $status AND r.scheduled_at <= datetime()
            RETURN r {.*, id: r.id} as reminder, u.external_id as user_external_id, u.phone_number as phone_number
            ORDER BY r.scheduled_at
            """,
            status=ReminderStatus.PENDING.value,
        )
        records = await result.data()
        return [{"reminder": r["reminder"], "user_external_id": r["user_external_id"], "phone_number": r["phone_number"]} for r in records]


async def update_reminder_status(
    reminder_id: str,
    status: ReminderStatus,
    error_message: str | None = None,
) -> None:
    """Update a reminder's status."""
    async with await get_session() as session:
        await session.run(
            """
            MATCH (r:Reminder {id: $reminder_id})
            SET r.status = $status, 
                r.last_attempt_at = datetime(),
                r.retry_count = r.retry_count + 1
            """ + ("SET r.error_message = $error_message" if error_message else ""),
            reminder_id=reminder_id,
            status=status.value,
            error_message=error_message,
        )


async def cancel_reminder(user_external_id: str, reminder_id: str) -> bool:
    """Cancel a pending reminder."""
    async with await get_session() as session:
        result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})-[:HAS_REMINDER]->(r:Reminder {id: $reminder_id})
            WHERE r.status = $pending_status
            SET r.status = $cancelled_status
            RETURN count(r) as updated
            """,
            user_external_id=user_external_id,
            reminder_id=reminder_id,
            pending_status=ReminderStatus.PENDING.value,
            cancelled_status=ReminderStatus.CANCELLED.value,
        )
        record = await result.single()
        return record["updated"] > 0


# =============================================================================
# CONVERSATION CONTEXT (For continuity across sessions)
# =============================================================================


async def save_conversation_context(
    user_external_id: str,
    summary: str,
    conversation_id: str | None = None,
    topics: list[str] | None = None,
    expires_at: datetime | None = None,
) -> dict[str, Any]:
    """Save conversation context for future reference."""
    async with await get_session() as session:
        result = await session.run(
            """
            MERGE (u:User {external_id: $user_external_id})
            CREATE (c:ConversationContext {
                id: randomUUID(),
                conversation_id: $conversation_id,
                summary: $summary,
                topics: $topics,
                created_at: datetime(),
                expires_at: $expires_at
            })
            CREATE (u)-[:HAS_CONTEXT]->(c)
            RETURN c {.*, id: c.id} as context
            """,
            user_external_id=user_external_id,
            conversation_id=conversation_id,
            summary=summary,
            topics=topics or [],
            expires_at=expires_at.isoformat() if expires_at else None,
        )
        record = await result.single()
        return record["context"]


async def get_recent_conversation_context(
    user_external_id: str,
    limit: int = 3,
) -> list[dict[str, Any]]:
    """Get recent conversation contexts that haven't expired."""
    async with await get_session() as session:
        result = await session.run(
            """
            MATCH (u:User {external_id: $user_external_id})-[:HAS_CONTEXT]->(c:ConversationContext)
            WHERE c.expires_at IS NULL OR c.expires_at > datetime()
            RETURN c {.*, id: c.id} as context
            ORDER BY c.created_at DESC
            LIMIT $limit
            """,
            user_external_id=user_external_id,
            limit=limit,
        )
        records = await result.data()
        return [r["context"] for r in records]
