"""
Single SQLite database for Daphne: reminders, onboarding, working_memory, local_chunks.

One file (daphne.db) under DATA_DIR or project root. FAISS index remains a separate file.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import aiosqlite

from .config import settings

logger = logging.getLogger(__name__)

if settings.data_dir:
    DB_PATH = Path(settings.data_dir) / "daphne.db"
else:
    DB_PATH = Path(__file__).parent.parent / "daphne.db"


@asynccontextmanager
async def get_db() -> AsyncIterator[aiosqlite.Connection]:
    """Get a connection to the shared Daphne database."""
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    try:
        yield db
    finally:
        await db.close()


async def init_db() -> None:
    """Create all four tables (and FTS5 for local_chunks) if they don't exist."""
    async with get_db() as db:
        # Reminders
        await db.execute("""
            CREATE TABLE IF NOT EXISTS reminders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                phone_number TEXT NOT NULL,
                content TEXT NOT NULL,
                remind_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL DEFAULT (datetime('now')),
                sent_at TEXT,
                error TEXT
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_reminders_due
            ON reminders (status, remind_at)
        """)
        # Onboarding (users)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS onboarding (
                phone_number TEXT PRIMARY KEY,
                completed_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        # Working memory
        await db.execute("""
            CREATE TABLE IF NOT EXISTS working_memory (
                user_id TEXT NOT NULL,
                key TEXT NOT NULL,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL DEFAULT (datetime('now')),
                PRIMARY KEY (user_id, key)
            )
        """)
        # Local store (Tier 2) + FTS5
        await db.execute("""
            CREATE TABLE IF NOT EXISTS local_chunks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL,
                source TEXT NOT NULL,
                content TEXT NOT NULL,
                created_at TEXT NOT NULL,
                faiss_row_id INTEGER
            )
        """)
        await db.execute("""
            CREATE VIRTUAL TABLE IF NOT EXISTS local_chunks_fts USING fts5(
                user_id,
                content,
                content='local_chunks',
                content_rowid='id'
            )
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS local_chunks_ai AFTER INSERT ON local_chunks BEGIN
                INSERT INTO local_chunks_fts(rowid, user_id, content) VALUES (new.id, new.user_id, new.content);
            END
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS local_chunks_ad AFTER DELETE ON local_chunks BEGIN
                INSERT INTO local_chunks_fts(local_chunks_fts, rowid, user_id, content) VALUES ('delete', old.id, old.user_id, old.content);
            END
        """)
        await db.execute("""
            CREATE TRIGGER IF NOT EXISTS local_chunks_au AFTER UPDATE ON local_chunks BEGIN
                INSERT INTO local_chunks_fts(local_chunks_fts, rowid, user_id, content) VALUES ('delete', old.id, old.user_id, old.content);
                INSERT INTO local_chunks_fts(rowid, user_id, content) VALUES (new.id, new.user_id, new.content);
            END
        """)
        await db.commit()
    logger.info(f"Daphne DB initialized at {DB_PATH} (reminders, onboarding, working_memory, local_chunks)")
