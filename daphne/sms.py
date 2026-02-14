"""
Telnyx SMS Handler for Daphne (Marvin + Graphiti)

Handles incoming SMS via Telnyx webhook, processes through Marvin agent,
and sends responses back via Telnyx API.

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
import json
import logging
from datetime import UTC, datetime, timezone, timedelta
from pathlib import Path
from time import time
from typing import NamedTuple

import marvin
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from marvin.engine.events import ToolCallEvent, ToolResultEvent
from marvin.handlers.handlers import AsyncHandler
from pydantic import BaseModel

from .agent import get_agent, set_session_user_id
from .config import settings
from .phone import normalize_phone
from .reminders import ReminderScheduler, is_onboarding_complete, mark_onboarding_complete
from .working_memory import format_working_memory, get_working_memory

logger = logging.getLogger(__name__)

# Override for --bypass-verification CLI flag (takes precedence over env)
_bypass_verification: bool = False


def _is_bypass_verification() -> bool:
    """True if phone-only login is allowed (env or --bypass-verification)."""
    return settings.chat_auth_bypass_verification or _bypass_verification

# Token validity: 30 days
TOKEN_EXPIRY_SECONDS = 30 * 24 * 3600

# Verification code expiry (5 min)
CODE_EXPIRY_SECONDS = 300
_pending_codes: dict[str, tuple[str, float]] = {}

ONBOARDING_MESSAGE = """Nice to meet you! I'm Daphne. A PKM assistant you can text with quick thoughts, notes and reminders. You can tell me things like 'Add milk to my shopping list' and I'll create the list and track the items for you.

Some examples:
- "Add Speed to my watchlist. That's one to watch with Dave on movie night"

- "Sammy panadol @ 7:15pm. Remind me when to redose."

- "Add Milk, bread, eggs, to my  shopping list. Remove cheese."

If you ask for reminders, I'll text you. You can text back to reschedule or follow up with notes or tasks. You can also text me directly at any time.

Before we get started, how about you tell me a bit about yourself? This helps me ground my data."""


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


def _generate_code() -> str:
    """Generate a 6-digit verification code."""
    import random
    return "".join(str(random.randint(0, 9)) for _ in range(6))


def _store_code(phone: str, code: str) -> None:
    """Store verification code with expiry."""
    global _pending_codes
    _pending_codes[phone] = (code, time() + CODE_EXPIRY_SECONDS)


def _verify_code(phone: str, code: str) -> bool:
    """Verify code and consume it. Returns True if valid."""
    global _pending_codes
    entry = _pending_codes.get(phone)
    if not entry:
        return False
    stored_code, expires = entry
    if time() > expires:
        del _pending_codes[phone]
        return False
    if not hmac.compare_digest(stored_code, code):
        return False
    del _pending_codes[phone]
    return True


# ============================================================================
# Message Queue
# ============================================================================


class QueuedMessage(NamedTuple):
    """A message queued for processing."""

    phone_number: str
    message_text: str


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

    def __init__(self, telnyx_client=None):
        self.telnyx = telnyx_client

    def get_thread(self, phone_number: str) -> marvin.Thread:
        """Get or create a persistent Marvin Thread for this phone number."""
        return marvin.Thread(id=f"sms-{phone_number}")

    async def send_sms(self, to: str, body: str):
        """Send an SMS via Telnyx API."""
        if not self.telnyx:
            logger.warning(f"No Telnyx client, would send to {to}: {body}")
            return

        try:
            msg = self.telnyx.messages.send(
                from_=settings.telnyx_phone_number,
                to=to,
                text=body,
            )
            logger.info(f"Sent SMS to {to}: {body[:50]}...")
        except Exception as e:
            logger.error(f"Failed to send SMS to {to}: {e}")

    async def _build_instructions(self, phone_number: str) -> str:
        """Build per-turn instructions with working memory injected."""
        now_utc = datetime.now(UTC)
        now_aest = now_utc.astimezone(timezone(timedelta(hours=10)))

        # Load working memory for this user
        memory = await get_working_memory(phone_number)
        memory_block = format_working_memory(memory)

        return (
            f"## Working Memory\n{memory_block}\n\n"
            f"The user's phone number is {phone_number}. "
            f"Use this exact value as: user_id for update_context and local_recall, "
            f"phone_number for reminders, and group_id for deep_recall and archive_memory.\n"
            f"Current time: {now_aest.strftime('%Y-%m-%d %H:%M %Z')} "
            f"(UTC: {now_utc.strftime('%Y-%m-%dT%H:%M:%S+00:00')})"
        )

    async def get_response(self, phone_number: str, message_text: str) -> str:
        """
        Process a message through the Marvin agent and return the response.

        Same logic as process_message but returns text instead of sending SMS.
        """
        logger.info(f"[{phone_number}] Chat: {message_text[:80]}")

        agent = get_agent()
        thread = self.get_thread(phone_number)

        try:
            set_session_user_id(phone_number)
            instructions = await self._build_instructions(phone_number)
            response = await asyncio.wait_for(
                marvin.say_async(
                    message_text,
                    agent=agent,
                    thread=thread,
                    instructions=instructions,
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
    ) -> None:
        """
        Process an incoming SMS through the Marvin agent.

        Uses marvin.say_async() with a persistent thread per phone number.
        The thread maintains conversation history automatically.
        """
        response = await self.get_response(phone_number, message_text)

        # Send final response via Telnyx
        await self.send_sms(to=phone_number, body=response)

        logger.info(f"[{phone_number}] Done. Response: {response[:80]}")


# ============================================================================
# FastAPI Application
# ============================================================================

_message_queue = MessageQueue()
_handler: SMSHandler | None = None
_scheduler: ReminderScheduler | None = None

app = FastAPI(
    title="Daphne SMS",
    description="Telnyx SMS webhook + web chat for Daphne",
    version="0.5.0",
)


@app.on_event("startup")
async def startup_event():
    """Start message queue workers and reminder scheduler on app startup."""
    global _handler, _scheduler

    telnyx_client = settings.get_telnyx_client()

    if telnyx_client:
        logger.info("Telnyx client initialized")
    else:
        logger.warning("Telnyx not configured - SMS will be logged only")

    # Start message queue
    _handler = SMSHandler(telnyx_client=telnyx_client)
    _message_queue.set_handler(_handler)
    await _message_queue.start()

    # Start reminder scheduler
    _scheduler = ReminderScheduler(telnyx_client=telnyx_client)
    await _scheduler.start()

    logger.info("Daphne SMS webhook ready")


@app.on_event("shutdown")
async def shutdown_event():
    await _message_queue.stop()
    if _scheduler:
        await _scheduler.stop()
    logger.info("Daphne SMS webhook shutdown")


# ============================================================================
# Chat frontend API
# ============================================================================


class AuthRequest(BaseModel):
    phone: str


class VerifyRequest(BaseModel):
    phone: str
    code: str


class ChatRequest(BaseModel):
    message: str


@app.get("/auth/config")
async def auth_config() -> dict:
    """Return auth config for the frontend (e.g. whether to show code step or phone-only login)."""
    return {"bypass_verification": _is_bypass_verification()}


@app.post("/auth/login")
async def auth_login(req: AuthRequest) -> dict:
    """
    Phone-only login when bypass_verification is enabled. Returns token without sending a code.
    When bypass is disabled, returns 403.
    """
    if not _is_bypass_verification():
        raise HTTPException(403, "Phone-only login is disabled")

    phone = normalize_phone(req.phone.strip())
    if not phone:
        raise HTTPException(400, "Invalid phone number")
    if not settings.is_phone_allowed(phone):
        raise HTTPException(403, "Phone number not authorized")

    token = _make_token(phone)
    show_onboarding = not await is_onboarding_complete(phone)
    out = {"token": token, "phone": phone, "show_onboarding": show_onboarding}
    if show_onboarding:
        out["onboarding_message"] = ONBOARDING_MESSAGE
    return out


@app.post("/auth/request-code")
async def auth_request_code(req: AuthRequest) -> dict:
    """
    Send a verification code to the phone.
    Phone must be on CHAT_ALLOWED_PHONES. SMS via Telnyx.
    Phone is normalized to E.164.
    """
    phone = normalize_phone(req.phone.strip())
    if not phone:
        raise HTTPException(400, "Invalid phone number")
    if not settings.is_phone_allowed(phone):
        raise HTTPException(403, "Phone number not authorized")

    code = _generate_code()
    _store_code(phone, code)

    telnyx_client = settings.get_telnyx_client()
    if not telnyx_client:
        raise HTTPException(503, "SMS not configured - cannot send verification code")

    try:
        telnyx_client.messages.send(
            from_=settings.telnyx_phone_number,
            to=phone,
            text=f"Your Daphne verification code is {code}. It expires in 5 minutes.",
        )
    except Exception as e:
        logger.error(f"Failed to send verification code to {phone}: {e}")
        raise HTTPException(503, "Failed to send verification code")

    return {"status": "sent"}


@app.post("/auth/verify")
async def auth_verify(req: VerifyRequest) -> dict:
    """Verify the code and return a token. Also returns show_onboarding."""
    phone = normalize_phone(req.phone.strip())
    if not phone:
        raise HTTPException(400, "Invalid phone number")
    if not settings.is_phone_allowed(phone):
        raise HTTPException(403, "Phone number not authorized")

    if not _verify_code(phone, req.code.strip()):
        raise HTTPException(401, "Invalid or expired code")

    token = _make_token(phone)
    show_onboarding = not await is_onboarding_complete(phone)
    out = {"token": token, "phone": phone, "show_onboarding": show_onboarding}
    if show_onboarding:
        out["onboarding_message"] = ONBOARDING_MESSAGE
    return out


@app.get("/onboarding-status")
async def onboarding_status(request: Request) -> dict:
    """Return whether to show the onboarding message. Requires auth."""
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "Missing or invalid Authorization header")
    token = auth[7:].strip()
    phone = _verify_token(token)
    if not phone:
        raise HTTPException(401, "Invalid or expired token")

    show_onboarding = not await is_onboarding_complete(phone)
    out = {"show_onboarding": show_onboarding}
    if show_onboarding:
        out["message"] = ONBOARDING_MESSAGE
    return out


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

    await mark_onboarding_complete(phone)
    response = await _handler.get_response(phone, req.message.strip())
    return {"response": response}


class _ToolEventHandler(AsyncHandler):
    """Captures tool call events and pushes them to a queue for streaming."""

    def __init__(self):
        self.queue: asyncio.Queue[dict] = asyncio.Queue()

    async def on_tool_call(self, event: ToolCallEvent):
        try:
            args = event.args_dict()
        except Exception:
            args = {}
        await self.queue.put({
            "type": "tool_call",
            "tool": event.message.tool_name,
            "args": args,
        })

    async def on_tool_result(self, event: ToolResultEvent):
        await self.queue.put({
            "type": "tool_result",
            "tool": event.message.tool_name,
        })


@app.post("/chat/stream")
async def chat_stream(req: ChatRequest, request: Request):
    """
    Streaming chat endpoint. Returns newline-delimited JSON:
      {"type":"tool_call","tool":"deep_recall","args":{...}}
      {"type":"tool_result","tool":"deep_recall"}
      {"type":"response","text":"Here's what I found..."}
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

    # Mark onboarding complete on first message
    await mark_onboarding_complete(phone)

    async def event_stream():
        handler = _ToolEventHandler()
        agent = get_agent()
        thread = _handler.get_thread(phone)

        instructions = await _handler._build_instructions(phone)

        # Run agent in background task so we can stream events as they arrive
        response_text = ""
        error_text = ""

        async def run_agent():
            nonlocal response_text, error_text
            try:
                set_session_user_id(phone)
                result = await asyncio.wait_for(
                    marvin.say_async(
                        req.message.strip(),
                        agent=agent,
                        thread=thread,
                        instructions=instructions,
                        handlers=[handler],
                    ),
                    timeout=120,
                )
                response_text = str(result) if result else "Hmm, I'm not sure what to say."
            except TimeoutError:
                error_text = "Sorry, that took too long. Try again?"
            except Exception as e:
                err = str(e)
                if "429" in err or "RESOURCE_EXHAUSTED" in err:
                    error_text = "I'm a bit busy right now. Try again in a minute!"
                else:
                    logger.error(f"[{phone}] Stream error: {e}", exc_info=True)
                    error_text = "Sorry, something went wrong. Try again?"
            # Signal done
            await handler.queue.put(None)

        task = asyncio.create_task(run_agent())

        try:
            while True:
                event = await handler.queue.get()
                if event is None:
                    break
                yield json.dumps(event) + "\n"

            # Final response
            text = response_text or error_text
            yield json.dumps({"type": "response", "text": text}) + "\n"
        finally:
            if not task.done():
                task.cancel()

    return StreamingResponse(event_stream(), media_type="application/x-ndjson")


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
# Telnyx webhooks
# ============================================================================


@app.post("/webhooks/telnyx")
async def handle_telnyx_webhook(request: Request):
    """
    Handle inbound SMS from Telnyx.

    Telnyx sends JSON with event_type "message.received".
    Queues the message for async processing and returns 200 immediately.
    Response is sent back via Telnyx API.
    """
    body = await request.json()
    data = body.get("data", {})
    event_type = data.get("event_type", "")

    if event_type == "message.received":
        payload = data.get("payload", {})
        raw_phone = payload.get("from", {}).get("phone_number", "")
        phone_number = normalize_phone(raw_phone) if raw_phone else ""
        message_text = (payload.get("text") or "").strip()

        logger.info(f"SMS from {phone_number or raw_phone}: {message_text[:80]}")

        if phone_number and message_text:
            await _message_queue.enqueue(
                QueuedMessage(
                    phone_number=phone_number,
                    message_text=message_text,
                )
            )
    elif event_type == "message.finalized":
        payload = data.get("payload", {})
        to = payload.get("to", [{}])[0].get("phone_number", "?")
        status = payload.get("to", [{}])[0].get("status", "?")
        logger.info(f"SMS delivery: {to} -> {status}")
    else:
        logger.debug(f"Telnyx event: {event_type}")

    return {"status": "ok"}


@app.get("/health")
async def health_check():
    return {"status": "healthy", "service": "daphne-sms"}


# ============================================================================
# Entry Point
# ============================================================================


def run_server(host: str | None = None, port: int | None = None):
    """Run the SMS webhook server. Use --bypass-verification to allow phone-only login."""
    import argparse
    import sys
    import uvicorn

    global _bypass_verification
    parser = argparse.ArgumentParser(description="Daphne SMS webhook and web chat")
    parser.add_argument(
        "--bypass-verification",
        action="store_true",
        help="Allow phone-only login (no SMS code); number alone is enough to log in",
    )
    args, argv = parser.parse_known_args(sys.argv[1:])
    if args.bypass_verification:
        _bypass_verification = True

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    host = host or settings.sms_webhook_host
    port = port or settings.sms_webhook_port

    logger.info(f"Starting Daphne SMS webhook on {host}:{port}")
    logger.info(f"Graphiti MCP: {settings.graphiti_mcp_url}")
    if _is_bypass_verification():
        logger.warning("Auth bypass enabled: phone-only login (no verification code)")

    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_server()
