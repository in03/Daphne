"""
Webhook handlers for ElevenLabs post-call events.

This module provides HTTP endpoints to receive webhooks from ElevenLabs:
- Post-call transcription: Save transcripts for context in future conversations
- Call initiation failure: Handle failed outbound calls for retries

These webhooks are configured in ElevenLabs Agent Settings > Webhooks.
"""

from typing import Any
import logging

from fastapi import FastAPI, Request, HTTPException
from pydantic import BaseModel

from elevenlabs import ElevenLabs
from elevenlabs.errors import BadRequestError

from fastapi.responses import HTMLResponse

from .config import settings
from .database import (
    get_session,
    get_or_create_user,
    save_conversation_context,
    User,
    List,
    ListItem,
    Reminder,
    Note,
    ConversationContext,
)
from sqlalchemy import select

logger = logging.getLogger(__name__)

# FastAPI app for webhook handling
app = FastAPI(
    title="Daphne Webhooks",
    description="Webhook handlers for ElevenLabs post-call events",
    version="0.1.0",
)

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

    # Save to database
    async with await get_session() as session:
        user = await get_or_create_user(session, user_id)
        await save_conversation_context(
            session,
            user.id,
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

    # TODO: Could notify the scheduler to retry or trigger SMS fallback
    # For now, the scheduler handles retries on its own interval


# =========================================================================
# ADMIN DASHBOARD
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
    """Simple admin dashboard showing all database content in tables."""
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
    
    async with await get_session() as session:
        users = (await session.execute(select(User))).scalars().all()
        lists = (await session.execute(select(List))).scalars().all()
        items = (await session.execute(select(ListItem))).scalars().all()
        reminders = (await session.execute(select(Reminder))).scalars().all()
        notes = (await session.execute(select(Note).limit(50))).scalars().all()
        convos = (await session.execute(select(ConversationContext).limit(20))).scalars().all()
    
    def table(headers: list[str], rows: list[list]) -> str:
        if not rows:
            return "<p><em>No data</em></p>"
        html = "<table><tr>" + "".join(f"<th>{h}</th>" for h in headers) + "</tr>"
        for row in rows:
            html += "<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>"
        return html + "</table>"
    
    def truncate(s: str, n: int = 80) -> str:
        return (s[:n] + "...") if s and len(s) > n else (s or "")
    
    users_table = table(
        ["ID", "External ID", "Phone", "Created"],
        [[u.id, u.external_id, u.phone_number or "-", u.created_at.strftime("%Y-%m-%d %H:%M")] for u in users]
    )
    
    lists_table = table(
        ["ID", "User ID", "Name", "Type", "Created"],
        [[l.id, l.user_id, l.name, l.list_type or "-", l.created_at.strftime("%Y-%m-%d %H:%M")] for l in lists]
    )
    
    items_table = table(
        ["ID", "List ID", "Content", "Created"],
        [[i.id, i.list_id, truncate(i.content), i.created_at.strftime("%Y-%m-%d %H:%M")] for i in items]
    )
    
    reminders_table = table(
        ["ID", "User ID", "Content", "Scheduled", "Status", "Retries"],
        [[r.id, r.user_id, truncate(r.content), r.scheduled_at.strftime("%Y-%m-%d %H:%M"), r.status, r.retry_count] for r in reminders]
    )
    
    notes_table = table(
        ["ID", "User ID", "Content", "Tags", "Created"],
        [[n.id, n.user_id, truncate(n.content), n.tags or "-", n.created_at.strftime("%Y-%m-%d %H:%M")] for n in notes]
    )
    
    convos_table = table(
        ["ID", "User ID", "Conv ID", "Summary", "Created"],
        [[c.id, c.user_id, truncate(c.conversation_id or "-", 20), truncate(c.summary), c.created_at.strftime("%Y-%m-%d %H:%M")] for c in convos]
    )
    
    html = f"""<!DOCTYPE html>
<html>
<head>
    <title>Daphne Admin</title>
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
    </style>
</head>
<body>
    <div style="display: flex; justify-content: space-between; align-items: center;">
        <h1>Daphne Admin</h1>
        <button onclick="localStorage.removeItem('daphne_admin_token'); location.href='/admin/login';" 
                style="padding: 0.5rem 1rem; background: #ff6b6b; border: none; border-radius: 4px; color: #fff; cursor: pointer;">
            Logout
        </button>
    </div>
    
    <h2>Users ({len(users)})</h2>
    {users_table}
    
    <h2>Lists ({len(lists)})</h2>
    {lists_table}
    
    <h2>List Items ({len(items)})</h2>
    {items_table}
    
    <h2>Reminders ({len(reminders)})</h2>
    {reminders_table}
    
    <h2>Notes ({len(notes)})</h2>
    {notes_table}
    
    <h2>Conversations ({len(convos)})</h2>
    {convos_table}
</body>
</html>"""
    
    return HTMLResponse(content=html)


@app.get("/health")
async def health_check() -> dict[str, str]:
    """Health check endpoint."""
    return {"status": "healthy"}


def run_webhook_server(host: str = "0.0.0.0", port: int = 8080):
    """
    Run the webhook server.

    This should be run separately from the MCP server,
    or behind a reverse proxy that routes to both.
    """
    import uvicorn

    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    run_webhook_server()
