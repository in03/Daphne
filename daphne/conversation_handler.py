"""
Marvin event handler that logs each conversation turn to the local store (Tier 2).

Captures user message and assistant message, then ingests via local_store in the background.
"""

import asyncio
import logging

from marvin.engine.events import ActorMessageEvent, UserMessageEvent
from marvin.engine.events import get_text_from_parts
from marvin.handlers.handlers import AsyncHandler

from .local_store import ingest_conversation

logger = logging.getLogger(__name__)


class ConversationLogHandler(AsyncHandler):
    """Logs each user/assistant exchange to the local store for hybrid search."""

    def __init__(self, user_id: str):
        self.user_id = user_id
        self._user_message: str = ""

    def _text_from_event_message(self, event: UserMessageEvent | ActorMessageEvent) -> str:
        """Extract plain text from event.message."""
        msg = getattr(event, "message", None)
        if msg is None:
            return ""
        try:
            parts = getattr(msg, "parts", None)
            if parts is not None:
                return get_text_from_parts(parts)
            if hasattr(msg, "text"):
                return str(msg.text)
            return str(msg)
        except Exception:
            return str(msg)

    async def on_user_message(self, event: UserMessageEvent) -> None:
        """Store user message content for this turn."""
        self._user_message = self._text_from_event_message(event)

    async def on_actor_message(self, event: ActorMessageEvent) -> None:
        """On full assistant message: ingest user + assistant to local store (fire-and-forget)."""
        assistant_text = self._text_from_event_message(event)

        user_msg = self._user_message or ""
        self._user_message = ""

        if not user_msg and not assistant_text:
            return

        asyncio.create_task(ingest_conversation(self.user_id, user_msg, assistant_text))