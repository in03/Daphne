"""
Cross-platform scheduler for reminder dispatch using APScheduler.

This module handles:
- Checking for due reminders at regular intervals
- Dispatching reminders via ElevenLabs (outbound calls) or SMS fallback
- Retry logic for failed reminder deliveries
"""

import asyncio
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .elevenlabs_client import ElevenLabsClient

import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from .config import settings
from .database import ReminderStatus, get_due_reminders, update_reminder_status

logger = logging.getLogger(__name__)


class ReminderScheduler:
    """
    Manages the scheduling and dispatch of reminders.

    Uses APScheduler with an async scheduler that works cross-platform
    (Windows, macOS, Linux) without requiring system cron.
    """

    def __init__(
        self,
        elevenlabs_client: "ElevenLabsClient | None" = None,
        sms_client: "SMSClient | None" = None,
    ):
        self.scheduler = AsyncIOScheduler()
        self.elevenlabs_client = elevenlabs_client
        self.sms_client = sms_client
        self._running = False

    def start(self):
        """Start the scheduler."""
        if self._running:
            logger.warning("Scheduler already running")
            return

        # Add job to check for due reminders
        self.scheduler.add_job(
            self._check_and_dispatch_reminders,
            trigger=IntervalTrigger(seconds=settings.reminder_check_interval_seconds),
            id="check_reminders",
            name="Check for due reminders",
            replace_existing=True,
        )

        self.scheduler.start()
        self._running = True
        logger.info(
            f"Reminder scheduler started (checking every {settings.reminder_check_interval_seconds}s)"
        )

    def stop(self):
        """Stop the scheduler gracefully."""
        if self._running:
            self.scheduler.shutdown(wait=True)
            self._running = False
            logger.info("Reminder scheduler stopped")

    async def _check_and_dispatch_reminders(self):
        """Check for due reminders and dispatch them."""
        logger.debug("Checking for due reminders...")

        due_reminders = await get_due_reminders()

        if not due_reminders:
            return

        logger.info(f"Found {len(due_reminders)} due reminders")

        for item in due_reminders:
            await self._dispatch_reminder(item)

    async def _dispatch_reminder(self, item: dict):
        """
        Dispatch a single reminder.

        Attempts SMS first (if configured), falls back to ElevenLabs call.
        """
        reminder = item["reminder"]
        user_external_id = item["user_external_id"]
        phone_number = item.get("phone_number")

        reminder_id = reminder["id"]
        content = reminder["content"]

        logger.info(f"Dispatching reminder {reminder_id}: {content[:50]}...")

        try:
            # Try SMS first (preferred method)
            if self.sms_client and phone_number:
                success = await self._send_via_sms(content, phone_number)
                if success:
                    await update_reminder_status(reminder_id, ReminderStatus.SENT)
                    logger.info(f"Reminder {reminder_id} sent via SMS")
                    return

            # Fallback to ElevenLabs outbound call
            if self.elevenlabs_client and phone_number:
                success = await self._send_via_elevenlabs(
                    user_external_id, phone_number, content
                )
                if success:
                    await update_reminder_status(reminder_id, ReminderStatus.SENT)
                    logger.info(f"Reminder {reminder_id} sent via ElevenLabs")
                    return

            # If we got here, delivery failed
            retry_count = reminder.get("retry_count", 0) + 1

            if retry_count >= settings.reminder_retry_attempts:
                await update_reminder_status(
                    reminder_id,
                    ReminderStatus.FAILED,
                    error_message="Max retries exceeded",
                )
                logger.error(f"Reminder {reminder_id} failed after max retries")
            else:
                logger.warning(
                    f"Reminder {reminder_id} failed, will retry "
                    f"({retry_count}/{settings.reminder_retry_attempts})"
                )

        except Exception as e:
            logger.exception(f"Error dispatching reminder {reminder_id}: {e}")
            await update_reminder_status(
                reminder_id, ReminderStatus.FAILED, error_message=str(e)
            )

    async def _send_via_elevenlabs(
        self, user_external_id: str, phone_number: str, content: str
    ) -> bool:
        """
        Send reminder via ElevenLabs outbound call.

        Returns True if successful.
        """
        if not self.elevenlabs_client:
            return False

        if not phone_number:
            logger.warning(f"No phone number for user {user_external_id}")
            return False

        try:
            # Initiate outbound call
            await self.elevenlabs_client.initiate_reminder_call(
                user_id=user_external_id,
                phone_number=phone_number,
                reminder_content=content,
            )
            return True

        except Exception as e:
            logger.error(f"ElevenLabs call failed: {e}")
            return False

    async def _send_via_sms(self, content: str, phone_number: str) -> bool:
        """
        Send reminder via SMS as fallback.

        Returns True if successful.
        """
        if not self.sms_client or not phone_number:
            return False

        try:
            await self.sms_client.send_message(
                to=phone_number,
                body=f"Reminder: {content}",
            )
            return True

        except Exception as e:
            logger.error(f"SMS send failed: {e}")
            return False


class SMSClient:
    """
    Simple SMS client for Twilio.

    Used as fallback when ElevenLabs calls fail.
    """

    def __init__(self):
        self.account_sid = settings.twilio_account_sid
        self.auth_token = settings.twilio_auth_token
        self.from_number = settings.twilio_phone_number
        self._client = None

    @property
    def is_configured(self) -> bool:
        return bool(self.account_sid and self.auth_token and self.from_number)

    def _get_client(self):
        if not self._client:
            try:
                from twilio.rest import Client

                self._client = Client(self.account_sid, self.auth_token)
            except ImportError:
                raise RuntimeError("Twilio library not installed. Run: uv add twilio")
        return self._client

    async def send_message(self, to: str, body: str) -> bool:
        """Send an SMS message."""
        if not self.is_configured:
            raise RuntimeError("Twilio not configured")

        # Twilio's client is sync, so we run it in a thread
        loop = asyncio.get_event_loop()
        client = self._get_client()

        def _send():
            message = client.messages.create(
                body=body,
                from_=self.from_number,
                to=to,
            )
            return message.sid

        await loop.run_in_executor(None, _send)
        return True


# Singleton scheduler instance
_scheduler: ReminderScheduler | None = None


def get_scheduler() -> ReminderScheduler:
    """Get or create the singleton scheduler instance."""
    global _scheduler
    if _scheduler is None:
        _scheduler = ReminderScheduler()
    return _scheduler


async def start_scheduler(
    elevenlabs_client: "ElevenLabsClient | None" = None,
):
    """
    Start the reminder scheduler with optional clients.

    Args:
        elevenlabs_client: Optional ElevenLabs client for outbound calls
    """
    global _scheduler

    sms_client = SMSClient() if SMSClient().is_configured else None

    _scheduler = ReminderScheduler(
        elevenlabs_client=elevenlabs_client,
        sms_client=sms_client,
    )
    _scheduler.start()

    return _scheduler
