"""
Twilio SMS Handler for Daphne (Marvin + Graphiti)

Handles incoming SMS via Twilio webhook, processes through Marvin agent,
and sends responses back via Twilio API.

Features:
- Message queuing for async processing (immediate webhook acknowledgment)
- Marvin Thread per phone number for persistent conversation context
- Phone number as Graphiti group_id for multi-tenancy
- Reminder scheduler runs as background task
- Web chat frontend (brutalist, mobile-friendly) with token auth
"""

import asyncio
import base64
import hashlib
import hmac
import html
import json
import logging
from datetime import UTC, datetime, timezone, timedelta
from pathlib import Path
from time import time
from typing import NamedTuple

import marvin
from fastapi import FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .agent import get_agent
from .config import settings
from .reminders import ReminderScheduler

logger = logging.getLogger(__name__)

# Token validity: 30 days
TOKEN_EXPIRY_SECONDS = 30 * 24 * 3600


def _make_token(phone: str) -> str:
    """Create signed token embedding phone number."""
    exp = int(time()) + TOKEN_EXPIRY_SECONDS
    payload = f"{phone}|{exp}"
    sig = hmac.new(
        settings.chat_auth_secret.encode(),
        payload.encode(),
        hashlib.sha256,
    ).hexdigest()
    data = base64.urlsafe_b64encode(json.dumps({"phone": phone, "exp": exp}).encode()).decode()
    return f"{data}.{sig}"


def _verify_token(token: str) -> str | None:
    """Verify token and return phone number, or None if invalid."""
    try:
        data, sig = token.rsplit(".", 1)
        payload = json.loads(base64.urlsafe_b64decode(data + "==").decode())
        phone = payload.get("phone")
        exp = payload.get("exp")
        if not phone or not exp:
            return None
        if exp < time():
            return None
        expected = hmac.new(
            settings.chat_auth_secret.encode(),
            f"{phone}|{exp}".encode(),
            hashlib.sha256,
        ).hexdigest()
        return phone if hmac.compare_digest(sig, expected) else None
    except Exception:
        return None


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
        self._handler: "SMSHandler | None" = None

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
    """Processes SMS messages through the Marvin agent with persistent threads."""

    def __init__(self, twilio_client=None):
        self.twilio_client = twilio_client

    def get_thread(self, phone_number: str) -> marvin.Thread:
        """Get or create a persistent Marvin Thread for this phone number."""
        return marvin.Thread(id=f"sms-{phone_number}")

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

    async def get_response(self, phone_number: str, message_text: str) -> str:
        """
        Process a message through the Marvin agent and return the response.

        Same logic as process_message but returns text instead of sending SMS.
        """
        logger.info(f"[{phone_number}] Chat: {message_text[:80]}")

        agent = get_agent()
        thread = self.get_thread(phone_number)

        try:
            now_utc = datetime.now(UTC)
            now_aest = now_utc.astimezone(timezone(timedelta(hours=10)))
            response = await asyncio.wait_for(
                marvin.say_async(
                    message_text,
                    agent=agent,
                    thread=thread,
                    instructions=(
                        f"The user's phone number is {phone_number}. "
                        f"Use this as the phone_number parameter for reminders.\n"
                        f"Current time: {now_aest.strftime('%Y-%m-%d %H:%M %Z')} "
                        f"(UTC: {now_utc.strftime('%Y-%m-%dT%H:%M:%S+00:00')})"
                    ),
                ),
                timeout=120,
            )

            return str(response) if response else "Hmm, I'm not sure what to say."

        except TimeoutError:
            logger.error(f"[{phone_number}] Agent timed out")
            return "Sorry, that took too long. Try again?"
        except Exception as e:
            error_str = str(e)
            if "429" in error_str or "RESOURCE_EXHAUSTED" in error_str:
                logger.warning(f"[{phone_number}] Rate limited: {error_str}")
                return "I'm a bit busy right now. Try again in a minute!"
            else:
                logger.error(f"[{phone_number}] Error: {e}", exc_info=True)
                return "Sorry, something went wrong. Try again?"

    async def process_message(
        self,
        phone_number: str,
        message_text: str,
        twilio_from_number: str,
    ) -> None:
        """
        Process an incoming SMS through the Marvin agent.

        Uses marvin.say_async() with a persistent thread per phone number.
        The thread maintains conversation history automatically.
        """
        response = await self.get_response(phone_number, message_text)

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
_scheduler: ReminderScheduler | None = None

app = FastAPI(
    title="Daphne SMS Webhook",
    description="Twilio SMS webhook handler for Daphne",
    version="0.4.0",
)


@app.on_event("startup")
async def startup_event():
    """Start message queue workers and reminder scheduler on app startup."""
    global _handler, _scheduler

    twilio_client = settings.get_twilio_client()

    if twilio_client:
        logger.info("Twilio client initialized")
    else:
        logger.warning("Twilio credentials not configured - responses will be logged only")

    # Start message queue
    _handler = SMSHandler(twilio_client=twilio_client)
    _message_queue.set_handler(_handler)
    await _message_queue.start()

    # Start reminder scheduler
    _scheduler = ReminderScheduler(twilio_client=twilio_client)
    await _scheduler.start()

    logger.info("Daphne SMS webhook ready")


@app.on_event("shutdown")
async def shutdown_event():
    await _message_queue.stop()
    if _scheduler:
        await _scheduler.stop()
    logger.info("Daphne SMS webhook shutdown")


def format_twiml(message: str) -> Response:
    """Format a TwiML response."""
    safe = html.escape(message)
    twiml = f'<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n    <Message>{safe}</Message>\n</Response>'
    return Response(content=twiml, media_type="application/xml")


# ============================================================================
# Chat frontend API
# ============================================================================


class AuthRequest(BaseModel):
    phone: str


class ChatRequest(BaseModel):
    message: str


@app.post("/auth")
async def chat_auth(req: AuthRequest) -> dict:
    """
    Exchange phone number for an auth token.
    Phone must be on the CHAT_ALLOWED_PHONES whitelist.
    """
    phone = req.phone.strip()
    if not phone:
        raise HTTPException(400, "Phone number required")
    # Normalize: accept with or without +
    if not phone.startswith("+"):
        phone = "+" + phone
    if not settings.is_phone_allowed(phone):
        raise HTTPException(403, "Phone number not authorized")
    token = _make_token(phone)
    return {"token": token, "phone": phone}


@app.post("/chat")
async def chat_message(req: ChatRequest, request: Request) -> dict:
    """
    Send a message to the agent. Requires Authorization: Bearer <token>.
    """
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Authorization header")
    token = auth[7:].strip()
    phone = _verify_token(token)
    if not phone:
        raise HTTPException(401, "Invalid or expired token")

    if not req.message.strip():
        raise HTTPException(400, "Message cannot be empty")

    if _handler is None:
        raise HTTPException(503, "Service not ready")

    response = await _handler.get_response(phone, req.message.strip())
    return {"response": response}


# ============================================================================
# Static files and PWA
# ============================================================================

_STATIC_DIR = Path(__file__).parent / "static"
if _STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")


@app.get("/")
async def index():
    """Serve the chat frontend."""
    index_path = _STATIC_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path)
    return Response(
        content='<p>Chat frontend not found. Run with static files in daphne/static/</p>',
        status_code=404,
    )


@app.get("/manifest.json")
async def manifest():
    """PWA manifest for Add to Home Screen."""
    manifest_path = _STATIC_DIR / "manifest.json"
    if manifest_path.exists():
        return FileResponse(manifest_path, media_type="application/manifest+json")
    return Response(status_code=404)


@app.get("/sw.js")
async def service_worker():
    """Minimal service worker for PWA installability."""
    sw_path = _STATIC_DIR / "sw.js"
    if sw_path.exists():
        return FileResponse(sw_path, media_type="application/javascript")
    return Response(status_code=404)


# ============================================================================
# Twilio webhooks
# ============================================================================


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
    """
    phone_number = From
    message_text = Body.strip()

    logger.info(f"SMS from {phone_number}: {message_text[:80]} (sid: {MessageSid})")

    if not message_text:
        return format_twiml("I didn't catch that. What can I help with?")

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
    logger.info(f"Graphiti MCP: {settings.graphiti_mcp_url}")

    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_server()
