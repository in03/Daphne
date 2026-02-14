"""
Working memory: lightweight per-user key-value store for active context.

Stored in SQLite (memory.db), separate from reminders.db.
Zero LLM cost -- the agent reads/writes structured context directly.
This sits between conversation history and Graphiti (archival).
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, UTC
from pathlib import Path

import aiosqlite

from .config import settings

logger = logging.getLogger(__name__)

# Separate database from reminders for clean separation of concerns
if settings.data_dir:
    MEMORY_DB_PATH = Path(settings.data_dir) / "memory.db"
else:
    MEMORY_DB_PATH = Path(__file__).parent.parent / "memory.db"


# ============================================================================
# Database
# ============================================================================


@asynccontextmanager
async def _get_db() -> AsyncIterator[aiosqlite.Connection]:
    """Get a database connection as an async context manager."""
    db = await aiosqlite.connect(MEMORY_DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    try:
        yield db
    finally:
        await db.close()


async def init_memory_db():
    """Create the working_memory table if it doesn't exist."""
    async with _get_db() as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS working_memory (
                user_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, key)
            )
        """)
        await db.commit()
    logger.info(f"Working memory DB initialized at {MEMORY_DB_PATH}")


# ============================================================================
# CRUD operations
# ============================================================================


async def get_working_memory(user_id: str) -> dict[str, str]:
    """
    Load all working memory entries for a user.

    Returns:
        Dict mapping keys to values, ordered by most recently updated.
    """
    await init_memory_db()
    async with _get_db() as db:
        cursor = await db.execute(
            "SELECT key, value FROM working_memory WHERE user_id = ? ORDER BY updated_at DESC",
            (user_id,),
        )
        rows = await cursor.fetchall()
        return {row["key"]: row["value"] for row in rows}


async def set_working_memory(user_id: str, key: str, value: str) -> None:
    """
    Set or update a working memory entry.

    If value is empty, the key is deleted instead.
    """
    await init_memory_db()

    if not value.strip():
        await delete_working_memory(user_id, key)
        return

    async with _get_db() as db:
        await db.execute(
            """
            INSERT INTO working_memory (user_id, key, value, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(user_id, key) DO UPDATE SET
                value = excluded.value,
                updated_at = excluded.updated_at
            """,
            (user_id, key, value, datetime.now(UTC).isoformat()),
        )
        await db.commit()

    # Automatic eviction: when key count exceeds threshold, move oldest to local store
    threshold = settings.working_memory_eviction_threshold
    async with _get_db() as db:
        cursor = await db.execute(
            "SELECT COUNT(*) FROM working_memory WHERE user_id = ?",
            (user_id,),
        )
        row = await cursor.fetchone()
        count = row[0] if row else 0

    if count > threshold:
        evict_count = min(5, count - (threshold - 5))
        if evict_count <= 0:
            evict_count = 1
        async with _get_db() as db:
            cursor = await db.execute(
                """
                SELECT key, value FROM working_memory
                WHERE user_id = ?
                ORDER BY updated_at ASC
                LIMIT ?
                """,
                (user_id, evict_count),
            )
            to_evict = await cursor.fetchall()
        from .local_store import ingest_evicted_working_memory

        for row in to_evict:
            try:
                await ingest_evicted_working_memory(user_id, row["key"], row["value"])
                await delete_working_memory(user_id, row["key"])
                logger.info(f"[{user_id}] Evicted working memory key to local store: {row['key']}")
            except Exception as e:
                logger.warning(f"Eviction failed for {row['key']}: {e}")

    logger.debug(f"[{user_id}] Working memory set: {key}")


async def delete_working_memory(user_id: str, key: str) -> bool:
    """
    Delete a working memory entry.

    Returns:
        True if the key existed and was deleted.
    """
    await init_memory_db()
    async with _get_db() as db:
        cursor = await db.execute(
            "DELETE FROM working_memory WHERE user_id = ? AND key = ?",
            (user_id, key),
        )
        await db.commit()
        return cursor.rowcount > 0


# ============================================================================
# Formatting for injection into LLM context
# ============================================================================


def format_working_memory(memory: dict[str, str]) -> str:
    """
    Format working memory as a structured text block for the system prompt.

    Produces a clean key-value list that LLMs recall accurately.
    """
    if not memory:
        return "(empty -- update with `update_context` as you learn about the user)"

    lines = []
    for key, value in memory.items():
        lines.append(f"- {key}: {value}")
    return "\n".join(lines)
