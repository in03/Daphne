"""
Webhook handlers for ElevenLabs and Twilio.

This module provides HTTP endpoints to receive webhooks from:
- ElevenLabs: Post-call transcription, call initiation failure
- Twilio: Inbound SMS messages (main user interface)

These webhooks are configured in:
- ElevenLabs Agent Settings > Webhooks
- Twilio Phone Number > Messaging Webhook
"""

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Any

from elevenlabs import AsyncElevenLabs, ElevenLabs
from elevenlabs.conversational_ai.conversation import (
    AgentChatResponsePartType, AsyncAudioInterface, AsyncConversation,
    ConversationInitiationData)
from elevenlabs.errors import BadRequestError
from fastapi import FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .config import settings
from .database import (get_all_relationship_types, get_or_create_user,
                       get_pending_reminders, get_recent_conversation_context,
                       get_session, save_conversation_context, update_user)

logger = logging.getLogger(__name__)

# FastAPI app for webhook handling
app = FastAPI(
    title="Daphne Webhooks",
    description="Webhook handlers for ElevenLabs post-call events",
    version="0.1.0",
)


@app.on_event("startup")
async def startup_event():
    """Initialize database on startup."""
    from .database import init_db
    try:
        await init_db()
        logger.info("Database initialized with constraints and indexes")
    except Exception as e:
        logger.error(f"Failed to initialize database: {e}")


# Sync ElevenLabs client for webhook signature verification
_elevenlabs_client = None


def get_elevenlabs_client() -> ElevenLabs:
    """Get or create the ElevenLabs client for webhook verification."""
    global _elevenlabs_client
    if _elevenlabs_client is None:
        _elevenlabs_client = ElevenLabs(api_key=settings.elevenlabs_api_key)
    return _elevenlabs_client


# =========================================================================
# POST-CALL TRANSCRIPTION WEBHOOK
# =========================================================================


class TranscriptTurn(BaseModel):
    """A single turn in the conversation transcript."""

    role: str
    message: str | None = None  # Can be None for tool calls or interruptions
    time_in_call_secs: int | None = None


class ConversationAnalysis(BaseModel):
    """Analysis results from ElevenLabs."""

    transcript_summary: str | None = None
    call_successful: str | None = None


class ConversationMetadata(BaseModel):
    """Metadata about the conversation."""

    start_time_unix_secs: int | None = None
    call_duration_secs: int | None = None


class DynamicVariables(BaseModel):
    """Dynamic variables passed at conversation start."""

    user_id: str | None = None


class ConversationInitData(BaseModel):
    """Conversation initiation data."""

    dynamic_variables: DynamicVariables | None = None


class PostCallTranscriptionData(BaseModel):
    """Data payload for post_call_transcription webhook."""

    agent_id: str
    conversation_id: str
    status: str | None = None
    user_id: str | None = None
    transcript: list[TranscriptTurn] | None = None
    metadata: ConversationMetadata | None = None
    analysis: ConversationAnalysis | None = None
    conversation_initiation_client_data: ConversationInitData | None = None


class PostCallTranscriptionEvent(BaseModel):
    """Full post_call_transcription webhook event."""

    type: str
    event_timestamp: int
    data: PostCallTranscriptionData


class CallInitiationFailureData(BaseModel):
    """Data payload for call_initiation_failure webhook."""

    agent_id: str
    conversation_id: str
    failure_reason: str | None = None
    metadata: dict[str, Any] | None = None


class CallInitiationFailureEvent(BaseModel):
    """Full call_initiation_failure webhook event."""

    type: str
    event_timestamp: int
    data: CallInitiationFailureData


def format_transcript(transcript: list[TranscriptTurn]) -> str:
    """Format transcript turns into a readable string."""
    if not transcript:
        return ""

    lines = []
    for turn in transcript:
        # Skip turns without messages (e.g., tool calls)
        if not turn.message:
            continue
        role = "User" if turn.role == "user" else "Agent"
        # Truncate long messages
        message = turn.message
        if len(message) > 150:
            message = message[:147] + "..."
        lines.append(f"{role}: {message}")

    return " | ".join(lines)


@app.post("/webhooks/elevenlabs")
async def handle_elevenlabs_webhook(request: Request) -> dict[str, str]:
    """
    Handle all ElevenLabs webhooks (post_call_transcription, call_initiation_failure).

    This is the main webhook endpoint - configure this URL in ElevenLabs settings.

    Returns:
        Acknowledgment with status 200
    """
    # Get raw body and signature
    body = await request.body()
    raw_body = body.decode("utf-8")
    signature = request.headers.get("ElevenLabs-Signature", "")

    # Verify signature using SDK
    if settings.elevenlabs_webhook_secret:
        try:
            client = get_elevenlabs_client()
            event = client.webhooks.construct_event(
                rawBody=raw_body,
                sig_header=signature,
                secret=settings.elevenlabs_webhook_secret,
            )
        except BadRequestError as e:
            logger.warning(f"Webhook signature verification failed: {e}")
            raise HTTPException(status_code=401, detail="Invalid signature")
    else:
        # No secret configured, parse without verification (dev mode)
        import json

        event = json.loads(raw_body)
        logger.warning("Webhook signature verification disabled - no secret configured")

    # Route to appropriate handler based on event type
    event_type = event.get("type")

    if event_type == "post_call_transcription":
        await handle_transcription_webhook(event)
    elif event_type == "call_initiation_failure":
        await handle_call_failure_webhook(event)
    else:
        logger.info(f"Received unknown webhook type: {event_type}")

    return {"status": "ok"}


async def handle_transcription_webhook(event: dict[str, Any]) -> None:
    """
    Handle post_call_transcription webhook.

    Saves the conversation transcript for future context injection.
    """
    try:
        data = PostCallTranscriptionData(**event.get("data", {}))
    except Exception as e:
        logger.error(f"Failed to parse transcription webhook: {e}")
        return

    logger.info(
        f"Received transcription webhook: conversation_id={data.conversation_id}, "
        f"status={data.status}"
    )

    # Extract user_id from dynamic_variables (passed at conversation start)
    user_id = None
    if data.conversation_initiation_client_data:
        dv = data.conversation_initiation_client_data.dynamic_variables
        if dv:
            user_id = dv.user_id

    # Fallback to user_id in data if not in dynamic_variables
    if not user_id:
        user_id = data.user_id

    if not user_id:
        logger.warning(
            f"No user_id in transcription webhook for conversation {data.conversation_id}"
        )
        return

    # Format transcript for storage
    transcript_text = ""
    if data.transcript:
        transcript_text = format_transcript(data.transcript)

    # Use analysis summary if available and transcript is too long
    if data.analysis and data.analysis.transcript_summary:
        if len(transcript_text) > 400:
            # Use summary for long conversations
            transcript_text = f"Summary: {data.analysis.transcript_summary}"

    if not transcript_text:
        logger.info(f"No transcript content for conversation {data.conversation_id}")
        return

    # Save to database (Neo4j)
    await get_or_create_user(user_id)
    await save_conversation_context(
        user_id,
        summary=transcript_text,
        conversation_id=data.conversation_id,
    )
    logger.info(f"Saved transcript for user {user_id}, conversation {data.conversation_id}")


async def handle_call_failure_webhook(event: dict[str, Any]) -> None:
    """
    Handle call_initiation_failure webhook.

    Logs the failure for monitoring. Retry logic is handled by the scheduler.
    """
    try:
        data = CallInitiationFailureData(**event.get("data", {}))
    except Exception as e:
        logger.error(f"Failed to parse call failure webhook: {e}")
        return

    logger.warning(
        f"Call initiation failed: conversation_id={data.conversation_id}, "
        f"reason={data.failure_reason}, agent_id={data.agent_id}"
    )

    # Log metadata for debugging
    if data.metadata:
        metadata_type = data.metadata.get("type")
        body = data.metadata.get("body", {})

        if metadata_type == "sip":
            logger.warning(
                f"SIP failure details: status_code={body.get('sip_status_code')}, "
                f"error={body.get('error_reason')}"
            )
        elif metadata_type == "twilio":
            logger.warning(
                f"Twilio failure details: CallSid={body.get('CallSid')}, "
                f"CallStatus={body.get('CallStatus')}"
            )


# =========================================================================
# TWILIO SMS WEBHOOK
# =========================================================================


class NoOpAudioInterface(AsyncAudioInterface):
    """
    A no-op audio interface for text-only conversations.
    
    ElevenLabs SDK requires an audio interface, but for SMS
    we only use text messages - no audio in/out.
    """

    async def start(self, input_callback):
        """No audio input for SMS."""
        pass

    async def stop(self):
        """Nothing to stop."""
        pass

    async def output(self, audio: bytes):
        """Ignore audio output for SMS."""
        pass

    async def interrupt(self):
        """Nothing to interrupt."""
        pass


# =========================================================================
# CONVERSATION SESSION MANAGEMENT
# =========================================================================

class ConversationSession:
    """
    Manages an active ElevenLabs conversation for a user.
    
    This allows multiple SMS messages to be sent to the same conversation,
    rather than creating a new conversation for each message.
    """

    def __init__(self, phone_number: str, conversation: AsyncConversation):
        self.phone_number = phone_number
        self.conversation = conversation
        self.created_at = datetime.now(UTC)

        # Response tracking - reset for each message
        self.agent_response_text = ""
        self.response_complete = asyncio.Event()
        self.last_response_time: float | None = None

        # MCP tool tracking
        self.active_mcp_tools: dict[str, Any] = {}
        self.tool_tracking_lock = asyncio.Lock()

        # Session state
        self.is_active = True
        self.message_count = 0

    def _check_and_set_complete(self):
        """Check if response is complete (have text and no active tools)."""
        if self.agent_response_text and len(self.active_mcp_tools) == 0:
            if not self.response_complete.is_set():
                logger.debug(f"[{self.phone_number}] No active tools, marking response complete")
                self.response_complete.set()

    async def on_agent_chat_response_part(self, text: str, part_type):
        """Called when agent sends text response parts."""
        if part_type == AgentChatResponsePartType.START:
            self.agent_response_text = text
            logger.debug(f"[{self.phone_number}] Agent response START: {text[:50]}...")
        elif part_type == AgentChatResponsePartType.DELTA:
            self.agent_response_text += text
        elif part_type == AgentChatResponsePartType.STOP:
            self.agent_response_text += text
            self.last_response_time = time.time()
            logger.debug(f"[{self.phone_number}] Agent response STOP, length: {len(self.agent_response_text)}")
            async with self.tool_tracking_lock:
                self._check_and_set_complete()

    async def on_agent_response(self, response: str):
        """Called when agent finishes responding (fallback)."""
        self.agent_response_text = response
        self.last_response_time = time.time()
        logger.debug(f"[{self.phone_number}] Agent response (fallback): {response[:50]}...")
        async with self.tool_tracking_lock:
            self._check_and_set_complete()

    async def track_mcp_tool_call(self, message: dict):
        """Track MCP tool call state."""
        mcp_tool_call = message.get("mcp_tool_call", {})
        tool_call_id = mcp_tool_call.get("tool_call_id")
        tool_name = mcp_tool_call.get("tool_name")
        state = mcp_tool_call.get("state")

        async with self.tool_tracking_lock:
            if state in ("loading", "awaiting_approval"):
                self.active_mcp_tools[tool_call_id] = {
                    "tool_name": tool_name,
                    "state": state,
                    "start_time": time.time()
                }
                logger.info(f"[{self.phone_number}] MCP tool started: {tool_name} (ID: {tool_call_id})")
            elif state in ("success", "failure"):
                if tool_call_id in self.active_mcp_tools:
                    tool_info = self.active_mcp_tools.pop(tool_call_id)
                    duration = time.time() - tool_info["start_time"]
                    logger.info(f"[{self.phone_number}] MCP tool completed: {tool_name} ({state}, {duration:.2f}s)")
                    self._check_and_set_complete()

    def reset_for_new_message(self):
        """Reset response state for a new incoming message."""
        self.agent_response_text = ""
        self.response_complete.clear()
        self.last_response_time = None
        self.active_mcp_tools.clear()
        self.message_count += 1

    async def send_message_and_wait(self, message: str, timeout: float = 120.0) -> str:
        """Send a message and wait for the agent's response."""
        self.reset_for_new_message()

        logger.debug(f"[{self.phone_number}] Sending message #{self.message_count}: {message[:50]}...")
        await self.conversation.send_user_message(message)

        try:
            await asyncio.wait_for(self.response_complete.wait(), timeout=timeout)
            response = self.agent_response_text.strip()
            logger.info(f"[{self.phone_number}] Got response: {response[:50]}...")
            return response
        except TimeoutError:
            if self.agent_response_text:
                logger.warning(f"[{self.phone_number}] Timeout but have partial response")
                return self.agent_response_text.strip()
            logger.warning(f"[{self.phone_number}] Timeout waiting for response")
            return "Sorry, I'm taking too long. Please try again."

    def mark_ended(self):
        """Mark this session as ended."""
        self.is_active = False
        logger.info(f"[{self.phone_number}] Session ended after {self.message_count} messages")


# Global registry of active conversation sessions per phone number
_active_sessions: dict[str, ConversationSession] = {}
_sessions_lock = asyncio.Lock()


async def get_or_create_session(phone_number: str) -> ConversationSession:
    """
    Get existing conversation session or create a new one.
    
    This allows follow-up SMS messages to continue the same conversation.
    """
    async with _sessions_lock:
        # Check for existing active session
        if phone_number in _active_sessions:
            session = _active_sessions[phone_number]
            if session.is_active and session.conversation._task and not session.conversation._task.done():
                logger.info(f"[{phone_number}] Reusing existing conversation session")
                return session
            else:
                # Session ended, remove it
                logger.debug(f"[{phone_number}] Existing session is no longer active, creating new one")
                del _active_sessions[phone_number]

        # Create new session
        logger.info(f"[{phone_number}] Creating new conversation session")
        session = await _create_new_session(phone_number)
        _active_sessions[phone_number] = session
        return session


async def _create_new_session(phone_number: str) -> ConversationSession:
    """Create a new ElevenLabs conversation session."""
    # Build user context
    try:
        dynamic_vars = await build_user_context_for_sms(phone_number)
        logger.debug(f"[{phone_number}] Built context: {dynamic_vars}")
    except Exception as e:
        logger.error(f"[{phone_number}] Failed to build context: {e}")
        dynamic_vars = {"user_id": phone_number}

    # Create client and config
    client = AsyncElevenLabs(api_key=settings.elevenlabs_api_key)
    config = ConversationInitiationData(
        dynamic_variables=dynamic_vars,
        user_id=phone_number,
    )

    # Create placeholder session (will be populated with conversation)
    session = None

    # Patch SDK methods (same as before)
    async def patched_start_session(self):
        if self.requires_auth:
            response = await self.client.conversational_ai.conversations.get_signed_url(
                agent_id=self.agent_id
            )
            signed_url = response.signed_url
            from elevenlabs.version import __version__
            separator = "&" if "?" in signed_url else "?"
            ws_url = f"{signed_url}{separator}source=python_sdk&version={__version__}"
        else:
            ws_url = self._get_wss_url()
        self._task = asyncio.create_task(self._run(ws_url))

    original_handle_message = AsyncConversation._handle_message_core_async

    async def patched_handle_message(self, message, message_handler):
        message_type = message.get("type")
        if message_type == "mcp_tool_call" and session:
            await session.track_mcp_tool_call(message)
        elif message_type == "agent_tool_response":
            tool_response = message.get("agent_tool_response", {})
            logger.info(f"Agent tool response: {tool_response.get('tool_name')} (error: {tool_response.get('is_error', False)})")
        await original_handle_message(self, message, message_handler)

    # Apply patches
    AsyncConversation.start_session = patched_start_session
    AsyncConversation._handle_message_core_async = patched_handle_message

    # Use a holder dict so callbacks can reference the session after it's created
    session_holder: dict[str, ConversationSession | None] = {"session": None}

    async def chat_response_callback(text: str, part_type):
        """Route chat response to session."""
        if session_holder["session"]:
            await session_holder["session"].on_agent_chat_response_part(text, part_type)

    async def agent_response_callback(response: str):
        """Route agent response to session."""
        if session_holder["session"]:
            await session_holder["session"].on_agent_response(response)

    # Create conversation with callbacks
    conversation = AsyncConversation(
        client=client,
        agent_id=settings.elevenlabs_agent_id,
        user_id=phone_number,
        requires_auth=True,
        audio_interface=NoOpAudioInterface(),
        config=config,
        callback_agent_chat_response_part=chat_response_callback,
        callback_agent_response=agent_response_callback,
    )

    # Create session object and register it with the holder
    session = ConversationSession(phone_number, conversation)
    session_holder["session"] = session

    # Start the conversation
    await conversation.start_session()

    # Wait for initialization
    max_wait = 5.0
    waited = 0.0
    while conversation._conversation_id is None and waited < max_wait:
        await asyncio.sleep(0.1)
        waited += 0.1

    if conversation._conversation_id is None:
        raise RuntimeError(f"Conversation failed to initialize for {phone_number}")

    logger.info(f"[{phone_number}] New session initialized (conv_id: {conversation._conversation_id[:20]}...)")

    # Start background cleanup when conversation ends
    asyncio.create_task(_monitor_session_end(phone_number, session))

    return session


async def _monitor_session_end(phone_number: str, session: ConversationSession):
    """Monitor for conversation end and clean up."""
    try:
        if session.conversation._task:
            await session.conversation._task
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.warning(f"[{phone_number}] Conversation task error: {e}")
    finally:
        session.mark_ended()
        async with _sessions_lock:
            if phone_number in _active_sessions and _active_sessions[phone_number] is session:
                del _active_sessions[phone_number]
                logger.info(f"[{phone_number}] Session removed from active sessions")


async def build_user_context_for_sms(phone_number: str) -> dict[str, Any]:
    """
    Build context data for an SMS user.
    
    Args:
        phone_number: The user's phone number (E.164 format)
        
    Returns:
        Dictionary of dynamic variables for the conversation
    """
    # Get or create user
    user = await get_or_create_user(phone_number)

    # Update user's phone number if not set
    if not user.get("phone_number"):
        await update_user(phone_number, phone_number=phone_number)

    # Get last 5 conversations
    recent_contexts = await get_recent_conversation_context(phone_number, limit=5)
    recent_conversations = "None yet."
    if recent_contexts:
        convos = []
        for i, ctx in enumerate(recent_contexts, 1):
            convos.append(f"{i}. {ctx.get('summary', '')}")
        recent_conversations = "\n".join(convos)

    # Get pending reminders count
    pending_reminders = await get_pending_reminders(phone_number)
    reminder_count = len(pending_reminders)

    # Get relationship types (the user's "lists")
    user_lists = await get_all_relationship_types(phone_number)

    return {
        "user_id": phone_number,
        "recent_conversations": recent_conversations,
        "pending_reminder_count": reminder_count,
        "user_lists": ", ".join(user_lists[:5]) if user_lists else "None yet.",
    }


async def process_sms_with_elevenlabs(
    phone_number: str,
    message: str,
    timeout_seconds: float = 120.0,
) -> str:
    """
    Process an SMS message through ElevenLabs conversational AI.
    
    Uses session management to reuse existing conversations for follow-up messages.
    New conversations are created automatically when needed and stay alive
    until the server ends them via mutual silence detection.
    
    Args:
        phone_number: User's phone number (used as user_id)
        message: The user's SMS message text
        timeout_seconds: Maximum time to wait for agent response
        
    Returns:
        The agent's text response
    """
    if not settings.elevenlabs_api_key or not settings.elevenlabs_agent_id:
        logger.error("ElevenLabs API key or Agent ID not configured")
        return "Sorry, I'm not configured properly. Please try again later."

    try:
        # Get or create a conversation session for this user
        session = await get_or_create_session(phone_number)

        # Send message and wait for response
        response = await session.send_message_and_wait(message, timeout=timeout_seconds)

        return response

    except Exception as e:
        logger.error(f"[{phone_number}] Error processing SMS: {e}", exc_info=True)

        # Try to clean up failed session
        async with _sessions_lock:
            if phone_number in _active_sessions:
                del _active_sessions[phone_number]

        return "Sorry, something went wrong. Please try again."


def format_twilio_response(message: str) -> Response:
    """
    Format a response in TwiML format for Twilio.
    
    Args:
        message: The text message to send back
        
    Returns:
        FastAPI Response with TwiML content
    """
    import html

    # Escape special XML characters to prevent broken TwiML
    safe_message = html.escape(message)
    twiml = f"""<?xml version="1.0" encoding="UTF-8"?>
<Response>
    <Message>{safe_message}</Message>
</Response>"""
    logger.debug(f"TwiML response: {twiml[:200]}...")
    return Response(content=twiml, media_type="application/xml")


@app.post("/webhooks/twilio/sms")
async def handle_twilio_sms(
    From: str = Form(...),
    To: str = Form(...),
    Body: str = Form(...),
    MessageSid: str = Form(None),
):
    """
    Handle incoming SMS messages from Twilio.
    
    This is the main entry point for SMS-based interactions with Daphne.
    
    Twilio sends:
    - From: The sender's phone number (E.164 format, e.g., +1234567890)
    - To: Your Twilio number
    - Body: The message text
    - MessageSid: Unique message identifier
    
    Configure this URL in Twilio Console:
    Phone Numbers > Your Number > Messaging > Webhook URL
    """
    try:
        phone_number = From
        message_text = Body.strip()

        logger.info(f"Received SMS from {phone_number} (MessageSid: {MessageSid}): {message_text[:50]}...")

        if not message_text:
            return format_twilio_response("I didn't receive any message. What can I help you with?")

        # Process through ElevenLabs
        response = await process_sms_with_elevenlabs(phone_number, message_text)

        logger.info(f"Responding to {phone_number}: {response[:50]}...")

        return format_twilio_response(response)
    except Exception as e:
        logger.error(f"Unexpected error in Twilio SMS handler: {e}", exc_info=True)
        import traceback
        logger.error(f"Full traceback: {traceback.format_exc()}")
        return format_twilio_response(
            f"Sorry, an unexpected error occurred: {str(e)[:100]}. Please try again later."
        )


@app.post("/webhooks/twilio/status")
async def handle_twilio_status(
    MessageSid: str = Form(None),
    MessageStatus: str = Form(None),
    From: str = Form(None),
    To: str = Form(None),
    ErrorCode: str = Form(None),
):
    """
    Handle SMS status callbacks from Twilio.
    
    This is optional but useful for tracking delivery status.
    """
    logger.info(
        f"SMS status update: {MessageSid} -> {MessageStatus}"
        f"{f' (error: {ErrorCode})' if ErrorCode else ''}"
    )
    return {"status": "ok"}


# =========================================================================
# ADMIN DASHBOARD (Graph-based view)
# =========================================================================

def check_admin_token(request: Request, token: str | None) -> bool:
    """Check if the provided token matches the admin token."""
    if not settings.admin_token:
        return True  # No auth required if not configured
    auth_header = request.headers.get("Authorization", "")
    header_token = auth_header.replace("Bearer ", "") if auth_header.startswith("Bearer ") else None
    provided_token = token or header_token
    return provided_token == settings.admin_token


@app.get("/admin/login", response_class=HTMLResponse)
async def admin_login():
    """Login page for admin dashboard."""
    html = """<!DOCTYPE html>
<html>
<head>
    <title>Daphne Admin - Login</title>
    <meta charset="utf-8">
    <style>
        body { font-family: system-ui, sans-serif; background: #1a1a2e; color: #eee; 
               display: flex; justify-content: center; align-items: center; min-height: 100vh; margin: 0; }
        .login-box { background: #2a2a4e; padding: 2rem; border-radius: 8px; width: 300px; }
        h1 { color: #00d4ff; margin-bottom: 1.5rem; font-size: 1.5rem; }
        input { width: 100%; padding: 0.75rem; margin-bottom: 1rem; border: 1px solid #444; 
                border-radius: 4px; background: #1a1a2e; color: #eee; box-sizing: border-box; }
        button { width: 100%; padding: 0.75rem; background: #00d4ff; color: #000; border: none; 
                 border-radius: 4px; cursor: pointer; font-weight: bold; }
        button:hover { background: #00b8e6; }
        .error { color: #ff6b6b; margin-bottom: 1rem; display: none; }
    </style>
</head>
<body>
    <div class="login-box">
        <h1>🌸 Daphne Admin</h1>
        <div class="error" id="error">Invalid token</div>
        <input type="password" id="token" placeholder="Admin Token" autofocus>
        <button onclick="login()">Login</button>
    </div>
    <script>
        // Check if already logged in
        if (localStorage.getItem('daphne_admin_token')) {
            window.location.href = '/admin';
        }
        
        function login() {
            const token = document.getElementById('token').value;
            fetch('/admin', { headers: { 'Authorization': 'Bearer ' + token } })
                .then(r => {
                    if (r.ok) {
                        localStorage.setItem('daphne_admin_token', token);
                        window.location.href = '/admin';
                    } else {
                        document.getElementById('error').style.display = 'block';
                    }
                });
        }
        
        document.getElementById('token').addEventListener('keypress', e => {
            if (e.key === 'Enter') login();
        });
    </script>
</body>
</html>"""
    return HTMLResponse(content=html)


@app.get("/admin", response_class=HTMLResponse)
async def admin_dashboard(request: Request, token: str | None = None):
    """Admin dashboard showing the knowledge graph."""
    if not check_admin_token(request, token):
        # Return page that checks localStorage and redirects
        html = """<!DOCTYPE html>
<html>
<head><title>Daphne Admin</title></head>
<body>
<script>
    const token = localStorage.getItem('daphne_admin_token');
    if (token) {
        fetch('/admin', { headers: { 'Authorization': 'Bearer ' + token } })
            .then(r => {
                if (r.ok) return r.text();
                localStorage.removeItem('daphne_admin_token');
                window.location.href = '/admin/login';
            })
            .then(html => {
                if (html) document.write(html);
            });
    } else {
        window.location.href = '/admin/login';
    }
</script>
</body>
</html>"""
        return HTMLResponse(content=html)

    # Query Neo4j for dashboard data
    async with await get_session() as session:
        # Get users
        users_result = await session.run("MATCH (u:User) RETURN u {.*, id: id(u)} as user")
        users = [r["user"] async for r in users_result]

        # Get entities (limit to recent 50)
        entities_result = await session.run(
            "MATCH (e:Entity) RETURN e {.*, id: id(e)} as entity ORDER BY e.created_at DESC LIMIT 50"
        )
        entities = [r["entity"] async for r in entities_result]

        # Get relationships (user -> entity)
        rels_result = await session.run(
            """
            MATCH (u:User)-[r]->(e:Entity) 
            RETURN u.external_id as user, type(r) as relationship, e.name as entity, 
                   properties(r) as properties
            ORDER BY r.added_at DESC LIMIT 100
            """
        )
        relationships = [dict(r) async for r in rels_result]

        # Get reminders
        reminders_result = await session.run(
            """
            MATCH (u:User)-[:HAS_REMINDER]->(r:Reminder)
            RETURN u.external_id as user, r {.*, id: r.id} as reminder
            ORDER BY r.scheduled_at DESC LIMIT 50
            """
        )
        reminders = [dict(r) async for r in reminders_result]

        # Get notes
        notes_result = await session.run(
            """
            MATCH (u:User)-[:NOTED]->(n:Note)
            OPTIONAL MATCH (n)-[:ABOUT]->(e:Entity)
            RETURN u.external_id as user, n {.*, id: n.id} as note, collect(e.name) as related
            ORDER BY n.created_at DESC LIMIT 50
            """
        )
        notes = [dict(r) async for r in notes_result]

        # Get conversation contexts
        contexts_result = await session.run(
            """
            MATCH (u:User)-[:HAS_CONTEXT]->(c:ConversationContext)
            RETURN u.external_id as user, c {.*, id: c.id} as context
            ORDER BY c.created_at DESC LIMIT 20
            """
        )
        contexts = [dict(r) async for r in contexts_result]

    def truncate(s: str, n: int = 80) -> str:
        if s is None:
            return "-"
        return (s[:n] + "...") if len(s) > n else s

    def format_props(props: dict) -> str:
        if not props:
            return "-"
        parts = []
        for k, v in props.items():
            if k in ("added_at", "completed_at") and v:
                parts.append(f"{k}: {str(v)[:10]}")
            elif v is not None:
                parts.append(f"{k}: {truncate(str(v), 20)}")
        return ", ".join(parts) if parts else "-"

    # Build tables
    users_rows = ""
    for u in users:
        users_rows += f'''<tr>
            <td>{u.get("external_id", "-")}</td>
            <td>{u.get("phone_number") or "-"}</td>
            <td>{str(u.get("created_at", "-"))[:19]}</td>
        </tr>'''

    entities_rows = ""
    for e in entities:
        entities_rows += f'''<tr>
            <td>{e.get("name", "-")}</td>
            <td>{e.get("type") or "-"}</td>
            <td>{str(e.get("created_at", "-"))[:19]}</td>
        </tr>'''

    rels_rows = ""
    for r in relationships:
        rels_rows += f'''<tr>
            <td>{truncate(r.get("user", "-"), 20)}</td>
            <td><span class="rel-type">{r.get("relationship", "-")}</span></td>
            <td>{r.get("entity", "-")}</td>
            <td>{format_props(r.get("properties", {}))}</td>
        </tr>'''

    reminders_rows = ""
    for r in reminders:
        rem = r.get("reminder", {})
        reminders_rows += f'''<tr>
            <td>{truncate(r.get("user", "-"), 20)}</td>
            <td>{truncate(rem.get("content", "-"))}</td>
            <td>{str(rem.get("scheduled_at", "-"))[:16]}</td>
            <td><span class="status-{rem.get('status', 'pending')}">{rem.get("status", "-")}</span></td>
        </tr>'''

    notes_rows = ""
    for n in notes:
        note = n.get("note", {})
        related = [x for x in n.get("related", []) if x]
        notes_rows += f'''<tr>
            <td>{truncate(n.get("user", "-"), 20)}</td>
            <td title="{note.get('content', '')}">{truncate(note.get("content", "-"))}</td>
            <td>{", ".join(note.get("tags", [])) or "-"}</td>
            <td>{", ".join(related) or "-"}</td>
        </tr>'''

    contexts_rows = ""
    for c in contexts:
        ctx = c.get("context", {})
        contexts_rows += f'''<tr>
            <td>{truncate(c.get("user", "-"), 20)}</td>
            <td title="{ctx.get('summary', '')}">{truncate(ctx.get("summary", "-"))}</td>
            <td>{str(ctx.get("created_at", "-"))[:16]}</td>
        </tr>'''

    html = f"""<!DOCTYPE html>
<html>
<head>
    <title>Daphne Admin - Knowledge Graph</title>
    <meta charset="utf-8">
    <style>
        body {{ font-family: system-ui, sans-serif; margin: 2rem; background: #1a1a2e; color: #eee; }}
        h1 {{ color: #00d4ff; }}
        h2 {{ color: #ff6b9d; margin-top: 2rem; border-bottom: 1px solid #444; padding-bottom: 0.5rem; }}
        table {{ border-collapse: collapse; width: 100%; margin: 1rem 0; }}
        th, td {{ border: 1px solid #444; padding: 0.5rem; text-align: left; }}
        th {{ background: #2a2a4e; }}
        tr:nth-child(even) {{ background: #222244; }}
        em {{ color: #888; }}
        .rel-type {{ 
            background: #4a4a8e; padding: 0.2rem 0.5rem; border-radius: 4px; 
            font-family: monospace; font-size: 0.9em;
        }}
        .status-pending {{ color: #ffa502; }}
        .status-sent {{ color: #2ed573; }}
        .status-failed {{ color: #ff4757; }}
        .status-cancelled {{ color: #888; }}
        .graph-hint {{
            background: #2a2a4e; padding: 1rem; border-radius: 8px; margin: 1rem 0;
            border-left: 4px solid #00d4ff;
        }}
    </style>
</head>
<body>
    <div style="display: flex; justify-content: space-between; align-items: center;">
        <h1>🌸 Daphne Admin - Knowledge Graph</h1>
        <div>
            <button onclick="location.reload();" 
                    style="padding: 0.5rem 1rem; background: #00d4ff; border: none; border-radius: 4px; color: #000; cursor: pointer; margin-right: 0.5rem;">
                Refresh
            </button>
            <button onclick="localStorage.removeItem('daphne_admin_token'); location.href='/admin/login';" 
                    style="padding: 0.5rem 1rem; background: #ff6b6b; border: none; border-radius: 4px; color: #fff; cursor: pointer;">
                Logout
            </button>
        </div>
    </div>
    
    <div class="graph-hint">
        <strong>Graph Model:</strong> Users connect to Entities via typed relationships (WATCH, BUY, READ, etc.).
        Properties on relationships track state (added_at, completed_at). No predefined lists - relationships ARE lists.
    </div>
    
    <h2>Users ({len(users)})</h2>
    <table>
        <tr><th>External ID</th><th>Phone</th><th>Created</th></tr>
        {users_rows if users_rows else '<tr><td colspan="3"><em>No users yet</em></td></tr>'}
    </table>
    
    <h2>Entities ({len(entities)})</h2>
    <table>
        <tr><th>Name</th><th>Type</th><th>Created</th></tr>
        {entities_rows if entities_rows else '<tr><td colspan="3"><em>No entities yet</em></td></tr>'}
    </table>
    
    <h2>Relationships ({len(relationships)})</h2>
    <table>
        <tr><th>User</th><th>Relationship</th><th>Entity</th><th>Properties</th></tr>
        {rels_rows if rels_rows else '<tr><td colspan="4"><em>No relationships yet</em></td></tr>'}
    </table>
    
    <h2>Reminders ({len(reminders)})</h2>
    <table>
        <tr><th>User</th><th>Content</th><th>Scheduled</th><th>Status</th></tr>
        {reminders_rows if reminders_rows else '<tr><td colspan="4"><em>No reminders yet</em></td></tr>'}
    </table>
    
    <h2>Notes ({len(notes)})</h2>
    <table>
        <tr><th>User</th><th>Content</th><th>Tags</th><th>Related To</th></tr>
        {notes_rows if notes_rows else '<tr><td colspan="4"><em>No notes yet</em></td></tr>'}
    </table>
    
    <h2>Conversation Contexts ({len(contexts)})</h2>
    <table>
        <tr><th>User</th><th>Summary</th><th>Created</th></tr>
        {contexts_rows if contexts_rows else '<tr><td colspan="3"><em>No contexts yet</em></td></tr>'}
    </table>
</body>
</html>"""

    return HTMLResponse(content=html)


@app.get("/health")
async def health_check() -> dict[str, str]:
    """Health check endpoint."""
    return {"status": "healthy"}


def run_webhook_server(host: str | None = None, port: int | None = None, reload: bool | None = None):
    """
    Run the webhook server.

    This should be run separately from the MCP server,
    or behind a reverse proxy that routes to both.

    Args:
        host: Host to bind to (defaults to settings.webhook_host)
        port: Port to bind to (defaults to settings.webhook_port)
        reload: Enable auto-reload on file changes (default: False in production)
    """
    import os

    import uvicorn

    # Configure logging FIRST - critical for debugging
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )

    # Use settings if not overridden
    host = host or settings.webhook_host
    port = port or settings.webhook_port

    # Default reload based on environment - disabled in production
    if reload is None:
        reload = os.environ.get("DEBUG", "").lower() in ("true", "1", "yes")

    logger.info(f"Starting webhook server on {host}:{port} (reload={reload})")

    # Uvicorn reload requires an import string, not the app object
    if reload:
        uvicorn.run(
            "src.webhooks:app",  # Import string for reload
            host=host,
            port=port,
            reload=reload,
        )
    else:
        # Direct app object works when reload is disabled (production)
        uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_webhook_server()
