"""
Cross-platform scheduler for reminder dispatch using APScheduler.

This module handles:
- Checking for due reminders at regular intervals
- Dispatching reminders via ElevenLabs (outbound calls) or SMS fallback
- Retry logic for failed reminder deliveries
"""

import asyncio
from datetime import datetime, timezone
from typing import Optional
import logging

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.interval import IntervalTrigger

from .config import settings
from .database import (
    get_session,
    get_due_reminders,
    update_reminder_status,
    increment_reminder_retry,
    ReminderStatus,
    Reminder,
    User,
)

logger = logging.getLogger(__name__)


class ReminderScheduler:
    """
    Manages the scheduling and dispatch of reminders.

    Uses APScheduler with an async scheduler that works cross-platform
    (Windows, macOS, Linux) without requiring system cron.
    """

    def __init__(
        self,
        elevenlabs_client: Optional["ElevenLabsClient"] = None,
        sms_client: Optional["SMSClient"] = None,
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

        async with await get_session() as session:
            due_reminders = await get_due_reminders(session)

            if not due_reminders:
                return

            logger.info(f"Found {len(due_reminders)} due reminders")

            for reminder in due_reminders:
                await self._dispatch_reminder(session, reminder)

    async def _dispatch_reminder(self, session, reminder: Reminder):
        """
        Dispatch a single reminder.

        Attempts ElevenLabs outbound call first, falls back to SMS if configured.
        """
        logger.info(f"Dispatching reminder {reminder.id}: {reminder.content[:50]}...")

        # Load the user to get contact info
        user = await session.get(User, reminder.user_id)

        try:
            # Try SMS first (preferred method)
            if self.sms_client and user.phone_number:
                success = await self._send_via_sms(reminder, user)
                if success:
                    await update_reminder_status(session, reminder.id, ReminderStatus.SENT)
                    logger.info(f"Reminder {reminder.id} sent via SMS")
                    return

            # Fallback to ElevenLabs outbound call
            if self.elevenlabs_client and user.phone_number:
                success = await self._send_via_elevenlabs(reminder, user)
                if success:
                    await update_reminder_status(session, reminder.id, ReminderStatus.SENT)
                    logger.info(f"Reminder {reminder.id} sent via ElevenLabs")
                    return

            # If we got here, delivery failed - increment retry count
            new_count = await increment_reminder_retry(session, reminder.id)

            # Check retry limit
            if new_count >= settings.reminder_retry_attempts:
                await update_reminder_status(
                    session,
                    reminder.id,
                    ReminderStatus.FAILED,
                    error_message="Max retries exceeded",
                    increment_retry=False,  # Already incremented above
                )
                logger.error(f"Reminder {reminder.id} failed after max retries")
            else:
                # Will retry on next check
                logger.warning(
                    f"Reminder {reminder.id} failed, will retry "
                    f"({new_count}/{settings.reminder_retry_attempts})"
                )

        except Exception as e:
            logger.exception(f"Error dispatching reminder {reminder.id}: {e}")
            await update_reminder_status(
                session, reminder.id, ReminderStatus.FAILED, error_message=str(e)
            )

    async def _send_via_elevenlabs(self, reminder: Reminder, user) -> bool:
        """
        Send reminder via ElevenLabs outbound call.

        Returns True if successful.
        """
        if not self.elevenlabs_client:
            return False

        if not user.phone_number:
            logger.warning(f"No phone number for user {user.external_id}")
            return False

        try:
            # Get user name from metadata if available
            user_name = None
            if user.metadata_:
                user_name = user.metadata_.get("name")

            # Initiate outbound call
            await self.elevenlabs_client.initiate_reminder_call(
                user_id=user.external_id,
                phone_number=user.phone_number,
                reminder_content=reminder.content,
                user_name=user_name,
            )
            return True

        except Exception as e:
            logger.error(f"ElevenLabs call failed: {e}")
            return False

    async def _send_via_sms(self, reminder: Reminder, user) -> bool:
        """
        Send reminder via SMS as fallback.

        Returns True if successful.
        """
        if not self.sms_client or not user.phone_number:
            return False

        try:
            await self.sms_client.send_message(
                to=user.phone_number,
                body=f"Reminder: {reminder.content}",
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
_scheduler: Optional[ReminderScheduler] = None


def get_scheduler() -> ReminderScheduler:
    """Get or create the singleton scheduler instance."""
    global _scheduler
    if _scheduler is None:
        _scheduler = ReminderScheduler()
    return _scheduler


async def start_scheduler(
    elevenlabs_client: Optional["ElevenLabsClient"] = None,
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

