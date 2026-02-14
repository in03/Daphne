"""
Working memory: lightweight per-user key-value store for active context.

Stored in shared daphne.db (working_memory table). Zero LLM cost.
"""

import logging
from datetime import datetime, UTC

from .db import get_db, init_db

logger = logging.getLogger(__name__)


async def _ensure_db():
    """Ensure shared DB and tables exist (idempotent)."""
    await init_db()


# ============================================================================
# CRUD operations
# ============================================================================


async def get_working_memory(user_id: str) -> dict[str, str]:
    """
    Load all working memory entries for a user.

    Returns:
        Dict mapping keys to values, ordered by most recently updated.
    """
    await _ensure_db()
    async with get_db() as db:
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
    await _ensure_db()

    if not value.strip():
        await delete_working_memory(user_id, key)
        return

    async with get_db() as db:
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

    logger.debug(f"[{user_id}] Working memory set: {key}")


async def delete_working_memory(user_id: str, key: str) -> bool:
    """
    Delete a working memory entry.

    Returns:
        True if the key existed and was deleted.
    """
    await _ensure_db()
    async with get_db() as db:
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
