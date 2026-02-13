"""
Reminder system with SQLite storage and async scheduler.

Simple, persistent reminders that fire SMS at the requested time.
No external dependencies beyond aiosqlite and Telnyx.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path

import aiosqlite

from .config import settings
from .phone import normalize_phone

logger = logging.getLogger(__name__)

# Database location - configurable via DAPHNE_DATA_DIR
if settings.data_dir:
    DB_PATH = Path(settings.data_dir) / "reminders.db"
else:
    DB_PATH = Path(__file__).parent.parent / "reminders.db"


class ReminderStatus(str, Enum):
    PENDING = "pending"
    SENT = "sent"
    FAILED = "failed"
    CANCELLED = "cancelled"


# ============================================================================
# Database
# ============================================================================


@asynccontextmanager
async def _get_db() -> AsyncIterator[aiosqlite.Connection]:
    """Get a database connection as an async context manager."""
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    await db.execute("PRAGMA journal_mode=WAL")
    try:
        yield db
    finally:
        await db.close()


async def init_db():
    """Create the reminders and onboarding tables if they don't exist."""
    async with _get_db() as db:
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
        await db.execute("""
            CREATE TABLE IF NOT EXISTS onboarding (
                phone_number TEXT PRIMARY KEY,
                completed_at TEXT NOT NULL DEFAULT (datetime('now'))
            )
        """)
        await db.commit()
    logger.info(f"Reminders DB initialized at {DB_PATH}")


async def is_onboarding_complete(phone_number: str) -> bool:
    """Check if user has completed onboarding (sent their first message)."""
    if phone_number != "cli":
        phone_number = normalize_phone(phone_number) or phone_number
    async with _get_db() as db:
        cursor = await db.execute(
            "SELECT 1 FROM onboarding WHERE phone_number = ?",
            (phone_number,),
        )
        return (await cursor.fetchone()) is not None


async def mark_onboarding_complete(phone_number: str) -> None:
    """Mark onboarding as complete for this user."""
    if phone_number != "cli":
        phone_number = normalize_phone(phone_number) or phone_number
    async with _get_db() as db:
        await db.execute(
            """
            INSERT INTO onboarding (phone_number) VALUES (?)
            ON CONFLICT(phone_number) DO NOTHING
            """,
            (phone_number,),
        )
        await db.commit()


async def create_reminder(phone_number: str, content: str, remind_at: datetime) -> dict:
    """
    Create a new reminder.

    Args:
        phone_number: Who to remind (phone number or 'cli' for terminal)
        content: What to remind about
        remind_at: When to fire the reminder (UTC datetime)

    Returns:
        Dict with the created reminder details
    """
    if phone_number != "cli":
        phone_number = normalize_phone(phone_number) or phone_number
    async with _get_db() as db:
        cursor = await db.execute(
            "INSERT INTO reminders (phone_number, content, remind_at) VALUES (?, ?, ?)",
            (phone_number, content, remind_at.isoformat()),
        )
        await db.commit()
        reminder_id = cursor.lastrowid

    logger.info(f"Reminder #{reminder_id} created for {phone_number} at {remind_at}: {content[:50]}")
    return {
        "id": reminder_id,
        "phone_number": phone_number,
        "content": content,
        "remind_at": remind_at.isoformat(),
        "status": ReminderStatus.PENDING.value,
    }


async def get_pending_reminders(phone_number: str | None = None) -> list[dict]:
    """Get pending reminders, optionally filtered by phone number."""
    if phone_number and phone_number != "cli":
        phone_number = normalize_phone(phone_number) or phone_number
    async with _get_db() as db:
        if phone_number:
            cursor = await db.execute(
                "SELECT * FROM reminders WHERE status = ? AND phone_number = ? ORDER BY remind_at",
                (ReminderStatus.PENDING.value, phone_number),
            )
        else:
            cursor = await db.execute(
                "SELECT * FROM reminders WHERE status = ? ORDER BY remind_at",
                (ReminderStatus.PENDING.value,),
            )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def get_due_reminders() -> list[dict]:
    """Get all reminders that are due now."""
    now = datetime.now(UTC).isoformat()
    async with _get_db() as db:
        cursor = await db.execute(
            "SELECT * FROM reminders WHERE status = ? AND remind_at <= ?",
            (ReminderStatus.PENDING.value, now),
        )
        rows = await cursor.fetchall()
        return [dict(row) for row in rows]


async def mark_sent(reminder_id: int):
    """Mark a reminder as sent."""
    async with _get_db() as db:
        await db.execute(
            "UPDATE reminders SET status = ?, sent_at = datetime('now') WHERE id = ?",
            (ReminderStatus.SENT.value, reminder_id),
        )
        await db.commit()


async def mark_failed(reminder_id: int, error: str):
    """Mark a reminder as failed."""
    async with _get_db() as db:
        await db.execute(
            "UPDATE reminders SET status = ?, error = ? WHERE id = ?",
            (ReminderStatus.FAILED.value, error, reminder_id),
        )
        await db.commit()


async def cancel_reminder(reminder_id: int, phone_number: str) -> bool:
    """
    Cancel a pending reminder.

    Returns True if the reminder was found and cancelled.
    """
    if phone_number != "cli":
        phone_number = normalize_phone(phone_number) or phone_number
    async with _get_db() as db:
        cursor = await db.execute(
            "UPDATE reminders SET status = ? WHERE id = ? AND phone_number = ? AND status = ?",
            (ReminderStatus.CANCELLED.value, reminder_id, phone_number, ReminderStatus.PENDING.value),
        )
        await db.commit()
        return cursor.rowcount > 0


# ============================================================================
# Scheduler
# ============================================================================


class ReminderScheduler:
    """
    Background task that checks for due reminders and dispatches them.

    Reminders are sent through Marvin's say_async() on the user's thread,
    so the agent is fully aware the reminder fired. The agent's response
    is then sent via SMS.

    Runs as an asyncio task - no APScheduler needed.
    """

    def __init__(self, telnyx_client=None, check_interval: int = 30):
        self.telnyx = telnyx_client
        self.check_interval = check_interval
        self._task: asyncio.Task | None = None
        self._running = False

    async def start(self):
        """Start the scheduler background task."""
        if self._running:
            return

        await init_db()
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info(f"Reminder scheduler started (checking every {self.check_interval}s)")

    async def stop(self):
        """Stop the scheduler."""
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        logger.info("Reminder scheduler stopped")

    async def _loop(self):
        """Main scheduler loop."""
        while self._running:
            try:
                await self._check_and_dispatch()
            except Exception as e:
                logger.error(f"Scheduler error: {e}", exc_info=True)

            await asyncio.sleep(self.check_interval)

    async def _check_and_dispatch(self):
        """Check for due reminders and send them."""
        due = await get_due_reminders()
        if not due:
            return

        logger.info(f"Found {len(due)} due reminders")
        for reminder in due:
            await self._dispatch(reminder)

    async def _dispatch(self, reminder: dict):
        """
        Dispatch a reminder through Marvin so the agent is aware.

        The reminder is injected into the user's thread via say_async(),
        and the agent's response is sent via SMS.
        """
        import marvin

        from .agent import get_agent

        reminder_id = reminder["id"]
        phone = reminder["phone_number"]
        content = reminder["content"]

        logger.info(f"Dispatching reminder #{reminder_id} to {phone}: {content[:50]}")

        # CLI reminders just log (no SMS)
        if phone == "cli":
            logger.info(f"CLI reminder #{reminder_id}: {content}")
            await mark_sent(reminder_id)
            return

        if not self.telnyx:
            logger.warning(f"No Telnyx client - reminder #{reminder_id} cannot be sent")
            await mark_failed(reminder_id, "Telnyx not configured")
            return

        try:
            # Run through Marvin on the user's thread so agent has context
            agent = get_agent()
            thread = marvin.Thread(id=f"sms-{phone}")

            response = await marvin.say_async(
                f"[SYSTEM] A reminder just fired for this user. "
                f"Reminder #{reminder_id}: \"{content}\". "
                f"Deliver this reminder to the user in a friendly way.",
                agent=agent,
                thread=thread,
            )

            # Send agent's response via SMS
            response = str(response) if response else f"⏰ Reminder: {content}"
            self.telnyx.messages.send(
                from_=settings.telnyx_phone_number,
                to=phone,
                text=response,
            )

            await mark_sent(reminder_id)
            logger.info(f"Reminder #{reminder_id} sent to {phone}: {response[:50]}")

        except Exception as e:
            logger.error(f"Failed to send reminder #{reminder_id}: {e}")
            # Fallback: try sending raw reminder without agent
            try:
                self.telnyx.messages.send(
                    from_=settings.telnyx_phone_number,
                    to=phone,
                    text=f"⏰ Reminder: {content}",
                )
                await mark_sent(reminder_id)
                logger.info(f"Reminder #{reminder_id} sent via fallback")
            except Exception as fallback_err:
                logger.error(f"Fallback also failed: {fallback_err}")
                await mark_failed(reminder_id, str(e))
