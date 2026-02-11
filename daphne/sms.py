"""
Twilio SMS Handler for Daphne (Marvin + Graphiti)

Handles incoming SMS via Twilio webhook, processes through Marvin agent,
and sends responses back via Twilio API.

Features:
- Message queuing for async processing (immediate webhook acknowledgment)
- Rolling conversation window per phone number for short-term context
- Phone number as Graphiti group_id for multi-tenancy
"""

import asyncio
import html
import logging
import time
from dataclasses import dataclass, field
from typing import NamedTuple

import marvin
from fastapi import FastAPI, Form, Response

from .agent import get_agent
from .config import settings

logger = logging.getLogger(__name__)


# ============================================================================
# Conversation Window - rolling short-term memory per user
# ============================================================================


@dataclass
class WindowMessage:
    """A message in the conversation window."""

    role: str  # "user" or "assistant"
    content: str
    timestamp: float = field(default_factory=time.time)


class ConversationWindow:
    """
    Rolling window of recent messages per phone number.

    Bridges the gap between user messages and Graphiti ingestion.
    Allows follow-up questions without requiring full Graphiti retrieval:

        "Add milk to shopping list" -> "Done"
        ... 2 mins ...
        "Also add butter" -> "Done" (knows it's the shopping list)
    """

    def __init__(
        self,
        max_messages: int | None = None,
        max_age_minutes: int | None = None,
    ):
        self.max_messages = max_messages or settings.context_window_max_messages
        self.max_age_minutes = max_age_minutes or settings.context_window_max_age_minutes
        self._windows: dict[str, list[WindowMessage]] = {}

    def add(self, phone: str, role: str, content: str):
        """Add a message to the window."""
        if phone not in self._windows:
            self._windows[phone] = []

        self._windows[phone].append(WindowMessage(role=role, content=content))

        # Trim to max size
        self._windows[phone] = self._windows[phone][-self.max_messages :]

    def get_context(self, phone: str) -> str:
        """Get formatted context string for the LLM prompt."""
        messages = self._get_recent(phone)
        if not messages:
            return ""

        lines = []
        for msg in messages:
            label = "User" if msg.role == "user" else "Daphne"
            lines.append(f"{label}: {msg.content}")

        return "\n".join(lines)

    def _get_recent(self, phone: str) -> list[WindowMessage]:
        """Get messages within the age window."""
        if phone not in self._windows:
            return []

        cutoff = time.time() - (self.max_age_minutes * 60)
        recent = [m for m in self._windows[phone] if m.timestamp > cutoff]
        self._windows[phone] = recent
        return recent

    def clear(self, phone: str):
        """Clear a user's window."""
        self._windows.pop(phone, None)


# ============================================================================
# Message Queue
# ============================================================================


class QueuedMessage(NamedTuple):
    """A message queued for processing."""

    phone_number: str
    message_text: str
    twilio_from_number: str
    message_sid: str | None


class MessageQueue:
    """Async message queue for SMS processing."""

    def __init__(self, max_workers: int = 3):
        self._queue: asyncio.Queue[QueuedMessage] = asyncio.Queue()
        self._workers: list[asyncio.Task] = []
        self._max_workers = max_workers
        self._running = False
        self._handler: SMSHandler | None = None

    def set_handler(self, handler: "SMSHandler"):
        self._handler = handler

    async def start(self):
        if self._running:
            return
        self._running = True
        for i in range(self._max_workers):
            task = asyncio.create_task(self._worker(i))
            self._workers.append(task)
        logger.info(f"Message queue started with {self._max_workers} workers")

    async def stop(self):
        self._running = False
        for task in self._workers:
            task.cancel()
        self._workers.clear()
        logger.info("Message queue stopped")

    async def enqueue(self, message: QueuedMessage):
        await self._queue.put(message)
        logger.info(f"[{message.phone_number}] Queued (size: {self._queue.qsize()})")

    async def _worker(self, worker_id: int):
        logger.debug(f"Worker {worker_id} started")
        while self._running:
            try:
                try:
                    message = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                except TimeoutError:
                    continue

                if self._handler is None:
                    logger.error("No handler set")
                    continue

                try:
                    await self._handler.process_message(
                        phone_number=message.phone_number,
                        message_text=message.message_text,
                        twilio_from_number=message.twilio_from_number,
                    )
                except Exception as e:
                    logger.error(f"Worker {worker_id} error: {e}", exc_info=True)
                finally:
                    self._queue.task_done()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Worker {worker_id} unexpected error: {e}", exc_info=True)


# ============================================================================
# SMS Handler
# ============================================================================

class SMSHandler:
    """Processes SMS messages through the Marvin agent."""

    def __init__(self, twilio_client=None):
        self.twilio_client = twilio_client
        self.conversations = ConversationWindow()

    async def send_sms(self, to: str, body: str, from_number: str | None = None):
        """Send an SMS via Twilio API."""
        if self.twilio_client is None:
            logger.warning(f"No Twilio client, would send to {to}: {body}")
            return

        try:
            from_num = from_number or settings.twilio_phone_number
            message = self.twilio_client.messages.create(
                to=to,
                from_=from_num,
                body=body,
            )
            logger.info(f"Sent SMS to {to}: {body[:50]}... (sid: {message.sid})")
        except Exception as e:
            logger.error(f"Failed to send SMS to {to}: {e}")

    async def process_message(
        self,
        phone_number: str,
        message_text: str,
        twilio_from_number: str,
    ) -> None:
        """
        Process an incoming SMS through the Marvin agent.

        1. Add user message to conversation window
        2. Set SMS context so tools can send intermediate messages
        3. Build context from recent messages
        4. Run Marvin agent (tools fire intermediates as they execute)
        5. Send final response via Twilio
        6. Add response to conversation window
        """
        logger.info(f"[{phone_number}] Processing: {message_text[:80]}")

        # Add to conversation window
        self.conversations.add(phone_number, "user", message_text)

        # Build context from recent conversation
        context = self.conversations.get_context(phone_number)
        agent = get_agent()

        try:
            # Build the prompt with conversation context
            if context:
                prompt = (
                    f"Continue the conversation. The user's phone number (and memory group) "
                    f"is {phone_number}.\n\n"
                    f"Recent conversation:\n{context}\n\n"
                    f"Respond to the user's latest message."
                )
            else:
                prompt = (
                    f"The user's phone number (and memory group) is {phone_number}.\n\n"
                    f"User: {message_text}\n\n"
                    f"Respond to the user."
                )

            # Run agent with timeout
            result = await asyncio.wait_for(
                asyncio.to_thread(marvin.run, prompt, agents=[agent]),
                timeout=120,
            )

            response = str(result) if result else "Hmm, I'm not sure what to say."

        except TimeoutError:
            logger.error(f"[{phone_number}] Agent timed out")
            response = "Sorry, that took too long. Try again?"
        except Exception as e:
            error_str = str(e)
            if "429" in error_str or "RESOURCE_EXHAUSTED" in error_str:
                logger.warning(f"[{phone_number}] Rate limited: {error_str}")
                response = "I'm a bit busy right now. Try again in a minute!"
            else:
                logger.error(f"[{phone_number}] Error: {e}", exc_info=True)
                response = "Sorry, something went wrong. Try again?"

        # Add response to conversation window
        self.conversations.add(phone_number, "assistant", response)

        # Send final response via Twilio
        await self.send_sms(
            to=phone_number,
            body=response,
            from_number=twilio_from_number,
        )

        logger.info(f"[{phone_number}] Done. Response: {response[:80]}")


# ============================================================================
# FastAPI Application
# ============================================================================

_message_queue = MessageQueue()
_handler: SMSHandler | None = None

app = FastAPI(
    title="Daphne SMS Webhook",
    description="Twilio SMS webhook handler for Daphne",
    version="0.4.0",
)


@app.on_event("startup")
async def startup_event():
    """Start message queue workers on app startup."""
    global _handler
    twilio_client = settings.get_twilio_client()

    if twilio_client:
        logger.info("Twilio client initialized")
    else:
        logger.warning("Twilio credentials not configured - responses will be logged only")

    _handler = SMSHandler(twilio_client=twilio_client)
    _message_queue.set_handler(_handler)
    await _message_queue.start()
    logger.info("Daphne SMS webhook ready")


@app.on_event("shutdown")
async def shutdown_event():
    await _message_queue.stop()
    logger.info("Daphne SMS webhook shutdown")


def format_twiml(message: str) -> Response:
    """Format a TwiML response."""
    safe = html.escape(message)
    twiml = f'<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n    <Message>{safe}</Message>\n</Response>'
    return Response(content=twiml, media_type="application/xml")


@app.post("/webhooks/twilio/sms")
async def handle_twilio_sms(
    From: str = Form(...),
    To: str = Form(...),
    Body: str = Form(...),
    MessageSid: str = Form(None),
):
    """
    Handle incoming SMS from Twilio.

    Queues the message for async processing and returns immediately.
    The actual response is sent via Twilio API after processing.

    Configure in Twilio Console:
    Phone Numbers > Your Number > Messaging > Webhook URL
    """
    phone_number = From
    message_text = Body.strip()

    logger.info(f"SMS from {phone_number}: {message_text[:80]} (sid: {MessageSid})")

    if not message_text:
        return format_twiml("I didn't catch that. What can I help with?")

    # Queue for async processing - intermediate messages are sent by tools
    await _message_queue.enqueue(
        QueuedMessage(
            phone_number=phone_number,
            message_text=message_text,
            twilio_from_number=To,
            message_sid=MessageSid,
        )
    )

    # Return empty response - all responses sent via Twilio API
    return Response(content="", media_type="application/xml")


@app.post("/webhooks/twilio/status")
async def handle_twilio_status(
    MessageSid: str = Form(None),
    MessageStatus: str = Form(None),
    ErrorCode: str = Form(None),
):
    """Handle SMS delivery status callbacks."""
    logger.info(f"SMS status: {MessageSid} -> {MessageStatus} (error: {ErrorCode})")
    return {"status": "ok"}


@app.get("/health")
async def health_check():
    return {"status": "healthy", "service": "daphne-sms"}


# ============================================================================
# Entry Point
# ============================================================================


def run_server(host: str | None = None, port: int | None = None):
    """Run the SMS webhook server."""
    import uvicorn

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    host = host or settings.sms_webhook_host
    port = port or settings.sms_webhook_port

    logger.info(f"Starting Daphne SMS webhook on {host}:{port}")
    logger.info(f"Context window: {settings.context_window_max_messages} messages, {settings.context_window_max_age_minutes} min")
    logger.info(f"Graphiti MCP: {settings.graphiti_mcp_url}")

    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_server()
