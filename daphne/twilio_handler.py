"""
Twilio SMS Handler for Daphne ADK Agent

Handles incoming SMS via Twilio webhook, processes through ADK agent,
and sends responses back. Features:

- Message queuing for async processing (immediate webhook acknowledgment)
- Intermediate responses ("Let me check!") before tool calls
- Session management with 10-minute sliding timeout
- Phone number as Graphiti group_id for multi-tenancy
"""

import asyncio
import logging
import time
from dataclasses import dataclass, field
from typing import NamedTuple

from fastapi import FastAPI, Form, Response
from google.adk.agents import Agent
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService, Session
from google.genai.types import Content, Part

from .agent import AGENT_INSTRUCTION, _get_graphiti_toolset
from .config import settings

logger = logging.getLogger(__name__)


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
    """
    Simple async message queue for SMS processing.

    Uses asyncio.Queue for in-memory queuing. For production with
    multiple instances, replace with Redis or similar.
    """

    def __init__(self, max_workers: int = 5):
        self._queue: asyncio.Queue[QueuedMessage] = asyncio.Queue()
        self._workers: list[asyncio.Task] = []
        self._max_workers = max_workers
        self._running = False
        self._handler: TwilioSMSHandler | None = None

    def set_handler(self, handler: "TwilioSMSHandler"):
        """Set the handler to use for processing messages."""
        self._handler = handler

    async def start(self):
        """Start worker tasks."""
        if self._running:
            return

        self._running = True
        for i in range(self._max_workers):
            task = asyncio.create_task(self._worker(i))
            self._workers.append(task)

        logger.info(f"Message queue started with {self._max_workers} workers")

    async def stop(self):
        """Stop worker tasks."""
        self._running = False
        for task in self._workers:
            task.cancel()
        self._workers.clear()
        logger.info("Message queue stopped")

    async def enqueue(self, message: QueuedMessage):
        """Add a message to the queue."""
        await self._queue.put(message)
        qsize = self._queue.qsize()
        logger.info(f"[{message.phone_number}] Queued message (queue size: {qsize})")

    async def _worker(self, worker_id: int):
        """Worker task that processes messages from the queue."""
        logger.debug(f"Worker {worker_id} started")

        while self._running:
            try:
                # Wait for a message with timeout to allow graceful shutdown
                try:
                    message = await asyncio.wait_for(self._queue.get(), timeout=1.0)
                except TimeoutError:
                    continue

                if self._handler is None:
                    logger.error("No handler set for message queue")
                    continue

                logger.debug(f"Worker {worker_id} processing message from {message.phone_number}")

                try:
                    await self._handler.process_message_async(
                        phone_number=message.phone_number,
                        message_text=message.message_text,
                        twilio_from_number=message.twilio_from_number,
                    )
                except Exception as e:
                    logger.error(
                        f"Worker {worker_id} error processing {message.phone_number}: {e}",
                        exc_info=True,
                    )
                finally:
                    self._queue.task_done()

            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Worker {worker_id} unexpected error: {e}", exc_info=True)

        logger.debug(f"Worker {worker_id} stopped")


# Global message queue
_message_queue = MessageQueue()

# Intermediate messages for different actions
INTERMEDIATE_MESSAGES = {
    "search": ["Let me check!", "Checking...", "One sec!"],
    "add": ["On it!", "Just a mo.", "Adding that now..."],
    "default": ["Working on it...", "One moment!"],
}


@dataclass
class UserSession:
    """Tracks a user's conversation session."""

    phone_number: str
    session_id: str
    last_activity: float = field(default_factory=time.time)
    message_count: int = 0

    def is_expired(self) -> bool:
        """Check if session has expired (configurable timeout)."""
        return (time.time() - self.last_activity) > settings.session_timeout_seconds

    def touch(self):
        """Update last activity timestamp."""
        self.last_activity = time.time()
        self.message_count += 1


class SessionManager:
    """
    Manages user sessions with sliding timeout.

    Sessions expire after 10 minutes of inactivity.
    Phone number is used as the session key.
    """

    def __init__(self):
        self._sessions: dict[str, UserSession] = {}
        self._adk_session_service = InMemorySessionService()
        self._lock = asyncio.Lock()

    async def get_or_create_session(self, phone_number: str) -> tuple[UserSession, Session, bool]:
        """
        Get existing session or create new one.

        Args:
            phone_number: User's phone number (E.164 format)

        Returns:
            Tuple of (UserSession, ADK Session, is_new_session)
        """
        async with self._lock:
            is_new = False

            # Check for existing session
            if phone_number in self._sessions:
                user_session = self._sessions[phone_number]

                if user_session.is_expired():
                    # Session expired, create new one
                    logger.info(f"[{phone_number}] Session expired, creating new")
                    del self._sessions[phone_number]
                    is_new = True
                else:
                    # Session still valid, renew timer
                    user_session.touch()
                    logger.info(
                        f"[{phone_number}] Reusing session (msg #{user_session.message_count})"
                    )

            if phone_number not in self._sessions:
                # Create new session
                session_id = f"sms-{phone_number}-{int(time.time())}"
                user_session = UserSession(
                    phone_number=phone_number,
                    session_id=session_id,
                )
                self._sessions[phone_number] = user_session
                is_new = True
                logger.info(f"[{phone_number}] New session created: {session_id}")

            # Get or create ADK session
            user_session = self._sessions[phone_number]
            adk_session = await self._adk_session_service.get_session(
                app_name="daphne",
                user_id=phone_number,
                session_id=user_session.session_id,
            )

            if adk_session is None:
                adk_session = await self._adk_session_service.create_session(
                    app_name="daphne",
                    user_id=phone_number,
                    session_id=user_session.session_id,
                )

            return user_session, adk_session, is_new

    async def end_session(self, phone_number: str):
        """Explicitly end a session."""
        async with self._lock:
            if phone_number in self._sessions:
                del self._sessions[phone_number]
                logger.info(f"[{phone_number}] Session ended")


class TwilioSMSHandler:
    """
    Handles SMS messages via Twilio webhook.

    Processes messages through ADK agent with intermediate responses.
    """

    def __init__(self, twilio_client=None):
        """
        Initialize handler.

        Args:
            twilio_client: Optional Twilio client for sending messages.
                          If None, responses are returned via webhook only.
        """
        self.twilio_client = twilio_client
        self.session_manager = SessionManager()

    def _create_agent_for_phone(self, phone_number: str) -> Agent:
        """
        Create an agent configured for a specific phone number.

        Each call creates a fresh MCP toolset because MCP connections are
        tied to the async event loop context. The toolset must be created
        and used within the same async context (i.e., within run_async).
        """
        # Phone number is the group_id for Graphiti multi-tenancy
        instruction = AGENT_INSTRUCTION.format(group_id=phone_number)

        # Create fresh toolset for this request
        tools = _get_graphiti_toolset()
        logger.info(f"[{phone_number}] Created agent with {len(tools)} toolset(s)")

        return Agent(
            model="gemini-2.5-flash",
            name="daphne",
            description="Personal knowledge assistant via SMS",
            instruction=instruction,
            tools=tools,
        )

    def _get_intermediate_message(self, tool_name: str) -> str:
        """Get an appropriate intermediate message for a tool call."""
        import random

        tool_lower = tool_name.lower()

        if "search" in tool_lower:
            messages = INTERMEDIATE_MESSAGES["search"]
        elif "add" in tool_lower or "memory" in tool_lower:
            messages = INTERMEDIATE_MESSAGES["add"]
        else:
            messages = INTERMEDIATE_MESSAGES["default"]

        return random.choice(messages)

    async def send_sms(self, to: str, body: str, from_number: str | None = None):
        """
        Send an SMS via Twilio.

        Args:
            to: Recipient phone number
            body: Message text
            from_number: Optional sender number (uses default if not provided)
        """
        if self.twilio_client is None:
            logger.warning(f"No Twilio client, would send to {to}: {body}")
            return

        try:
            # Import here to avoid dependency if not using Twilio
            message = self.twilio_client.messages.create(
                to=to,
                from_=from_number,
                body=body,
            )
            logger.info(f"Sent SMS to {to}: {body[:50]}... (sid: {message.sid})")
        except Exception as e:
            logger.error(f"Failed to send SMS to {to}: {e}")

    async def process_message_async(
        self,
        phone_number: str,
        message_text: str,
        twilio_from_number: str,
    ) -> None:
        """
        Process an incoming SMS asynchronously (from queue).

        All responses are sent via Twilio API, not returned.

        Args:
            phone_number: User's phone number (E.164 format)
            message_text: The SMS message text
            twilio_from_number: Twilio number to send messages from
        """
        logger.info(f"[{phone_number}] Processing: {message_text[:50]}...")

        # Get or create session
        logger.debug(f"[{phone_number}] Getting session...")
        user_session, adk_session, is_new = await self.session_manager.get_or_create_session(
            phone_number
        )
        logger.debug(f"[{phone_number}] Session ready: {user_session.session_id}")

        # Create agent for this user (phone number = group_id)
        logger.debug(f"[{phone_number}] Creating agent with group_id={phone_number}...")
        agent = self._create_agent_for_phone(phone_number)
        logger.debug(f"[{phone_number}] Agent created")

        # Create runner
        logger.debug(f"[{phone_number}] Creating runner...")
        runner = Runner(
            agent=agent,
            app_name="daphne",
            session_service=self.session_manager._adk_session_service,
        )
        logger.debug(f"[{phone_number}] Runner ready, starting run_async...")

        # Track if we've sent an intermediate message
        intermediate_sent = False
        final_response = ""

        # Convert message to Content object (ADK requirement)
        user_content = Content(role="user", parts=[Part(text=message_text)])

        try:
            # Run agent with timeout (MCP tool calls can hang)
            timeout_seconds = 120  # 2 minutes max for full agent run
            event_count = 0

            async def run_with_events():
                nonlocal event_count, intermediate_sent, final_response
                async for event in runner.run_async(
                    user_id=phone_number,
                    session_id=user_session.session_id,
                    new_message=user_content,
                ):
                    event_count += 1
                    event_author = getattr(event, "author", "unknown")
                    content = getattr(event, "content", None)
                    parts = list(getattr(content, "parts", None) or [])

                    # Log all events for debugging
                    has_text = any(getattr(p, "text", None) for p in parts)
                    has_fc = any(getattr(p, "function_call", None) for p in parts)
                    has_fr = any(getattr(p, "function_response", None) for p in parts)
                    logger.info(
                        f"[{phone_number}] Event #{event_count} author={event_author!r} "
                        f"parts={len(parts)} text={has_text} fc={has_fc} fr={has_fr}"
                    )

                    for part in parts:
                        # Detect function_call (tool invocation)
                        fc = getattr(part, "function_call", None)
                        if fc:
                            tool_name = getattr(fc, "name", "unknown_tool")
                            logger.info(f"[{phone_number}] Tool call: {tool_name}")
                            if not intermediate_sent:
                                intermediate_msg = self._get_intermediate_message(tool_name)
                                if self.twilio_client:
                                    await self.send_sms(
                                        to=phone_number,
                                        body=intermediate_msg,
                                        from_number=twilio_from_number,
                                    )
                                    intermediate_sent = True
                                    logger.info(
                                        f"[{phone_number}] Sent intermediate for "
                                        f"{tool_name}: {intermediate_msg}"
                                    )

                        # Log function responses (tool results)
                        fr = getattr(part, "function_response", None)
                        if fr:
                            fr_name = getattr(fr, "name", "unknown")
                            logger.info(f"[{phone_number}] Tool response: {fr_name}")

                        # Capture any text from model/agent (not user); keep last
                        part_text = getattr(part, "text", None)
                        if part_text and isinstance(part_text, str) and event_author != "user":
                            final_response = part_text.strip() or final_response
                            logger.info(
                                f"[{phone_number}] Captured text from {event_author!r} "
                                f"({len(part_text)} chars)"
                            )

            await asyncio.wait_for(run_with_events(), timeout=timeout_seconds)
            logger.info(f"[{phone_number}] Agent run complete, {event_count} events")

        except TimeoutError:
            logger.error(f"[{phone_number}] Agent run timed out after {timeout_seconds}s")
            final_response = "Sorry, that took too long. Try again?"
        except Exception as e:
            error_str = str(e)
            # Check for rate limit errors
            if "429" in error_str or "RESOURCE_EXHAUSTED" in error_str:
                logger.warning(f"[{phone_number}] Rate limited by Gemini API: {error_str}")
                final_response = "I'm a bit busy right now. Try again in a minute!"
            else:
                logger.error(
                    f"[{phone_number}] Error processing message: {e}", exc_info=True
                )
                final_response = "Sorry, something went wrong. Try again?"

        # Fallback: if we didn't capture text from the stream, get last agent
        # response from session (Runner appends events during run_async)
        if not final_response:
            try:
                updated = await self.session_manager._adk_session_service.get_session(
                    app_name="daphne",
                    user_id=phone_number,
                    session_id=user_session.session_id,
                )
                if updated and getattr(updated, "events", None):
                    for ev in reversed(updated.events):
                        if getattr(ev, "author", None) == "user":
                            continue
                        content = getattr(ev, "content", None)
                        parts = getattr(content, "parts", None) or []
                        for p in parts:
                            t = getattr(p, "text", None)
                            if t and isinstance(t, str) and t.strip():
                                final_response = t.strip()
                                logger.info(
                                    f"[{phone_number}] Used last session event text "
                                    f"({len(final_response)} chars)"
                                )
                                break
                        if final_response:
                            break
            except Exception as fallback_err:
                logger.debug(f"[{phone_number}] Session fallback: {fallback_err}")

        # Send final response
        if not final_response:
            final_response = "Hmm, I'm not sure what to say. Try again?"

        if self.twilio_client:
            await self.send_sms(
                to=phone_number,
                body=final_response,
                from_number=twilio_from_number,
            )
        else:
            logger.warning(f"[{phone_number}] No Twilio client, response: {final_response}")

        logger.info(f"[{phone_number}] Completed processing")


# Global handler instance
_handler: TwilioSMSHandler | None = None


def get_handler() -> TwilioSMSHandler:
    """Get or create the global handler instance."""
    global _handler
    if _handler is None:
        _handler = TwilioSMSHandler()
    return _handler


def init_handler(twilio_client=None) -> TwilioSMSHandler:
    """Initialize the handler with optional Twilio client."""
    global _handler
    _handler = TwilioSMSHandler(twilio_client=twilio_client)
    return _handler


# ============================================================================
# FastAPI Webhook Endpoints
# ============================================================================

app = FastAPI(
    title="Daphne SMS Webhook",
    description="Twilio SMS webhook handler for Daphne ADK Agent",
    version="0.1.0",
)


@app.on_event("startup")
async def startup_event():
    """Start message queue workers on app startup."""
    handler = get_handler()
    _message_queue.set_handler(handler)
    await _message_queue.start()
    logger.info("Daphne SMS webhook ready")


@app.on_event("shutdown")
async def shutdown_event():
    """Stop message queue workers on app shutdown."""
    await _message_queue.stop()
    logger.info("Daphne SMS webhook shutdown")


def format_twiml_response(message: str) -> Response:
    """Format a response in TwiML format for Twilio."""
    import html

    safe_message = html.escape(message)
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Message>{safe_message}</Message>
</Response>"""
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

    Immediately acknowledges the webhook and queues the message for
    async processing. Responses are sent via Twilio API.

    Configure this URL in Twilio Console:
    Phone Numbers > Your Number > Messaging > Webhook URL
    """
    phone_number = From
    message_text = Body.strip()

    logger.info(f"SMS received from {phone_number}: {message_text[:50]}... (sid: {MessageSid})")

    if not message_text:
        # Empty message - respond immediately
        return format_twiml_response("I didn't get that. What can I help with?")

    # Queue for async processing
    await _message_queue.enqueue(
        QueuedMessage(
            phone_number=phone_number,
            message_text=message_text,
            twilio_from_number=To,
            message_sid=MessageSid,
        )
    )

    # Return empty response - actual response sent via Twilio API
    return {"status": "queued"}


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
    """Health check endpoint."""
    return {"status": "healthy", "service": "daphne-sms"}


# ============================================================================
# CLI Entry Point
# ============================================================================


def run_server(host: str | None = None, port: int | None = None):
    """Run the webhook server."""
    import uvicorn

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    # Use settings if not overridden
    host = host or settings.sms_webhook_host
    port = port or settings.sms_webhook_port

    # Initialize handler with Twilio client
    twilio_client = settings.get_twilio_client()
    if twilio_client:
        logger.info("Twilio client initialized for intermediate messages")
        init_handler(twilio_client=twilio_client)
    else:
        logger.warning("Twilio credentials not configured - intermediate messages disabled")
        init_handler()

    logger.info(f"Starting Daphne SMS webhook server on {host}:{port}")
    logger.info(f"Session timeout: {settings.session_timeout_minutes} minutes")
    logger.info(f"Graphiti MCP URL: {settings.graphiti_mcp_url}")
    logger.info(f"Graphiti Group ID: {settings.graphiti_group_id}")

    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_server()
