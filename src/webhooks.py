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
from typing import Any

from elevenlabs import AsyncElevenLabs, ElevenLabs
from elevenlabs.conversational_ai.conversation import (
    AgentChatResponsePartType,
    AsyncAudioInterface,
    AsyncConversation,
    ConversationInitiationData,
)
from elevenlabs.errors import BadRequestError
from fastapi import FastAPI, Form, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .config import settings
from .database import (
    get_all_relationship_types,
    get_or_create_user,
    get_pending_reminders,
    get_recent_conversation_context,
    get_session,
    save_conversation_context,
    update_user,
)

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
    timeout_seconds: float = 30.0,
) -> str:
    """
    Process an SMS message through ElevenLabs conversational AI.
    
    Creates a text-only conversation, sends the user's message,
    waits for the agent response, then closes the session.
    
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

    # Build user context
    try:
        dynamic_vars = await build_user_context_for_sms(phone_number)
        logger.debug(f"Built context for {phone_number}: {dynamic_vars}")
    except Exception as e:
        logger.error(f"Failed to build user context for {phone_number}: {e}", exc_info=True)
        dynamic_vars = {"user_id": phone_number}  # At minimum, agent needs user_id for tools

    # Create async ElevenLabs client
    client = AsyncElevenLabs(api_key=settings.elevenlabs_api_key)

    # Track the agent's response (use chat response parts for text)
    agent_response_text = ""
    response_complete = asyncio.Event()
    last_response_time = None

    # Track MCP tool calls to ensure we wait for completion
    active_mcp_tools = {}  # tool_call_id -> state
    tool_tracking_lock = asyncio.Lock()

    def check_and_set_complete():
        """Check if we should mark response as complete (no active tools and have text)."""
        # Only mark complete if we have text AND no active tools
        if agent_response_text and len(active_mcp_tools) == 0:
            if not response_complete.is_set():
                logger.debug("No active tools, marking response complete")
                response_complete.set()

    async def on_agent_chat_response_part(text: str, part_type):
        """Called when agent sends text response parts (streaming)."""
        nonlocal agent_response_text, last_response_time

        if part_type == AgentChatResponsePartType.START:
            agent_response_text = text
            logger.debug(f"Agent response START: {text[:50]}...")
        elif part_type == AgentChatResponsePartType.DELTA:
            agent_response_text += text
        elif part_type == AgentChatResponsePartType.STOP:
            agent_response_text += text
            last_response_time = time.time()
            logger.debug(f"Agent response STOP, final length: {len(agent_response_text)}")
            # Check if we can mark complete (may have active tools)
            async with tool_tracking_lock:
                check_and_set_complete()

    async def on_agent_response(response: str):
        """Called when agent finishes responding (fallback)."""
        nonlocal agent_response_text, last_response_time
        agent_response_text = response
        last_response_time = time.time()
        logger.debug(f"Agent response (fallback): {response[:50]}...")
        # Check if we can mark complete
        async with tool_tracking_lock:
            check_and_set_complete()

    # Create conversation config with dynamic variables
    config = ConversationInitiationData(
        dynamic_variables=dynamic_vars,
        user_id=phone_number,
    )

    # Create the conversation
    conversation = None
    try:
        # Workaround for SDK bug: AsyncConversation.start_session() calls _get_signed_url()
        # synchronously, but it should await it. We'll patch start_session to handle this.
        original_start_session = AsyncConversation.start_session

        async def patched_start_session(self):
            """Patched version that properly awaits get_signed_url for async clients."""
            if self.requires_auth:
                # Get signed URL manually with await
                response = await self.client.conversational_ai.conversations.get_signed_url(
                    agent_id=self.agent_id
                )
                signed_url = response.signed_url
                # Append source and version query parameters
                from elevenlabs.version import __version__
                separator = "&" if "?" in signed_url else "?"
                ws_url = f"{signed_url}{separator}source=python_sdk&version={__version__}"
            else:
                ws_url = self._get_wss_url()

            self._task = asyncio.create_task(self._run(ws_url))

        # Patch the method
        AsyncConversation.start_session = patched_start_session

        # Patch message handler to track MCP tool calls
        original_handle_message_core_async = AsyncConversation._handle_message_core_async

        async def patched_handle_message_core_async(self, message, message_handler):
            """Patched message handler that tracks MCP tool calls and agent_tool_response."""
            message_type = message.get("type")

            # Track MCP tool calls
            if message_type == "mcp_tool_call":
                mcp_tool_call = message.get("mcp_tool_call", {})
                tool_call_id = mcp_tool_call.get("tool_call_id")
                tool_name = mcp_tool_call.get("tool_name")
                state = mcp_tool_call.get("state")  # loading, awaiting_approval, success, failure

                async with tool_tracking_lock:
                    if state in ("loading", "awaiting_approval"):
                        active_mcp_tools[tool_call_id] = {
                            "tool_name": tool_name,
                            "state": state,
                            "start_time": time.time()
                        }
                        logger.info(f"MCP tool call started: {tool_name} (ID: {tool_call_id}, state: {state})")
                    elif state in ("success", "failure"):
                        if tool_call_id in active_mcp_tools:
                            tool_info = active_mcp_tools.pop(tool_call_id)
                            duration = time.time() - tool_info["start_time"]
                            logger.info(f"MCP tool call completed: {tool_name} (ID: {tool_call_id}, state: {state}, duration: {duration:.2f}s)")
                            # Check if we should mark response complete now
                            check_and_set_complete()
                        else:
                            logger.debug(f"MCP tool call completed (untracked): {tool_name} (ID: {tool_call_id}, state: {state})")

            # Track agent_tool_response (non-MCP tools)
            elif message_type == "agent_tool_response":
                tool_response = message.get("agent_tool_response", {})
                tool_name = tool_response.get("tool_name")
                tool_call_id = tool_response.get("tool_call_id")
                is_error = tool_response.get("is_error", False)
                logger.info(f"Agent tool response: {tool_name} (ID: {tool_call_id}, error: {is_error})")

            # Call original handler
            await original_handle_message_core_async(self, message, message_handler)

        # Apply the patch
        AsyncConversation._handle_message_core_async = patched_handle_message_core_async

        conversation = AsyncConversation(
            client=client,
            agent_id=settings.elevenlabs_agent_id,
            user_id=phone_number,
            requires_auth=True,  # Use auth with patched method
            audio_interface=NoOpAudioInterface(),
            config=config,
            callback_agent_chat_response_part=on_agent_chat_response_part,
            callback_agent_response=on_agent_response,  # Fallback
        )

        logger.info(f"Starting ElevenLabs conversation for {phone_number}")

        # Start the session (now with our patched version)
        await conversation.start_session()
        logger.debug(f"Conversation session started for {phone_number}")

        # Wait for conversation to be fully initialized (conversation_id set)
        # This happens when conversation_initiation_metadata is received
        max_wait_time = 5.0  # Maximum time to wait for initialization
        wait_interval = 0.1  # Check every 100ms
        waited = 0.0
        while conversation._conversation_id is None and waited < max_wait_time:
            await asyncio.sleep(wait_interval)
            waited += wait_interval

        if conversation._conversation_id is None:
            logger.error(f"Conversation failed to initialize within {max_wait_time}s for {phone_number}")
            return "Sorry, I'm having trouble starting our conversation. Please try again."

        logger.debug(f"Conversation initialized (ID: {conversation._conversation_id[:20]}...) for {phone_number}")

        # Small delay to ensure websocket is ready
        await asyncio.sleep(0.5)

        # Send the user's message
        logger.debug(f"Sending user message to agent: {message[:50]}...")
        await conversation.send_user_message(message)

        # Wait for response with extended timeout
        # Since transactions are quick and agent has built-in timeout, we use a longer timeout
        # This allows MCP tools to complete without rushing
        extended_timeout = max(timeout_seconds, 120.0)  # At least 120 seconds
        try:
            logger.debug(f"Waiting for agent response (timeout: {extended_timeout}s, tracking MCP tool calls)...")
            await asyncio.wait_for(
                response_complete.wait(),
                timeout=extended_timeout,
            )
            logger.info(f"Received agent response for {phone_number}: {agent_response_text[:50]}...")
        except TimeoutError:
            # Check if we have active tools
            async with tool_tracking_lock:
                if active_mcp_tools:
                    logger.warning(f"Timeout but {len(active_mcp_tools)} MCP tools still active for {phone_number}")
                else:
                    logger.warning(f"Timeout waiting for ElevenLabs response for {phone_number} after {extended_timeout}s")

            # If we have partial text, return it
            if agent_response_text:
                logger.info(f"Returning partial response after timeout: {agent_response_text[:50]}...")
                return agent_response_text.strip()
            return "Sorry, I'm taking too long to respond. Please try again."

        # Get the response
        response_text = None
        if agent_response_text:
            response_text = agent_response_text.strip()
        else:
            logger.warning(f"No response text collected for {phone_number}")
            response_text = "I didn't have anything to say. How can I help you?"

        # Don't call end_session() - that causes "client ended call" in ElevenLabs
        # Instead, spawn a background task to wait for server to end naturally
        # This allows us to return the HTTP response immediately while keeping
        # the conversation alive until mutual silence detection kicks in
        if conversation._task and not conversation._task.done():
            asyncio.create_task(
                _wait_for_conversation_end(conversation, phone_number)
            )
            conversation = None  # Prevent finally block from touching it

        return response_text

    except Exception as e:
        logger.error(f"Error in ElevenLabs conversation for {phone_number}: {e}", exc_info=True)
        import traceback
        logger.error(f"Full traceback: {traceback.format_exc()}")
        return f"Sorry, something went wrong: {str(e)[:100]}. Please try again."
    finally:
        # Only clean up if conversation wasn't handed off to background task
        if conversation and conversation._task and not conversation._task.done():
            logger.debug(f"Force-cancelling conversation task for {phone_number}")
            conversation._task.cancel()
            try:
                await conversation._task
            except (asyncio.CancelledError, Exception):
                pass


async def _wait_for_conversation_end(conversation, phone_number: str):
    """
    Wait for ElevenLabs server to end the conversation naturally.
    
    This runs in the background after we've returned the HTTP response,
    allowing the conversation to end via mutual silence detection rather
    than the client forcefully closing it.
    """
    server_end_timeout = 3600.0  # 1 hour max - server's silence detection should kick in much sooner
    
    try:
        if conversation._task and not conversation._task.done():
            logger.debug(f"Background: waiting for server to end conversation for {phone_number}")
            await asyncio.wait_for(
                asyncio.shield(conversation._task),
                timeout=server_end_timeout,
            )
            logger.info(f"Conversation ended naturally by server for {phone_number}")
    except TimeoutError:
        logger.warning(f"Server didn't end conversation within {server_end_timeout}s for {phone_number}, forcing close")
        if conversation._task and not conversation._task.done():
            conversation._task.cancel()
            try:
                await conversation._task
            except asyncio.CancelledError:
                pass
    except asyncio.CancelledError:
        logger.debug(f"Background conversation wait was cancelled for {phone_number}")
    except Exception as e:
        logger.warning(f"Error waiting for conversation end for {phone_number}: {e}")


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
