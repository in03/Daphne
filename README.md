# Daphne

A conversational Personal Knowledge Management System (PKMS) that leverages AI for context-aware, transactional knowledge management via **SMS text messages** and voice calls.

## Overview

Daphne is a "scratchpad" style system that lets users manage:
- **Lists** (watchlists, grocery lists, todo lists, etc.)
- **Reminders** with scheduled delivery via voice call or SMS
- **Notes** for random ideas and information
- **Conversation context** for continuity across sessions

**Primary interface**: SMS text messages via Twilio → ElevenLabs Conversational AI

The system uses ElevenLabs Conversational AI for natural language understanding and tool execution, with all knowledge stored locally via MCP (Model Context Protocol).

## Architecture

```
┌───────────────────────────────────────────────────────────────────────────┐
│                              User's Phone                                  │
│                          SMS Text Message                                  │
└─────────────────────────────────┬─────────────────────────────────────────┘
                                  │
                                  ▼
┌───────────────────────────────────────────────────────────────────────────┐
│                           Twilio Cloud                                     │
│                    POST /webhooks/twilio/sms                               │
└─────────────────────────────────┬─────────────────────────────────────────┘
                                  │
                                  ▼
┌───────────────────────────────────────────────────────────────────────────┐
│                          Daphne Webhook Server                             │
│                                                                            │
│   1. Receive SMS                                                           │
│   2. Build user context (lists, reminders, prior conversations)            │
│   3. Start ElevenLabs conversation with dynamic variables                  │
│   4. Send user message to agent                                            │
│   5. Wait for agent response                                               │
│   6. Reply via Twilio SMS                                                  │
└─────────────────────────────────┬─────────────────────────────────────────┘
                                  │
              ┌───────────────────┼───────────────────┐
              │                   │                   │
              ▼                   ▼                   ▼
┌──────────────────┐  ┌──────────────────┐  ┌──────────────────┐
│ ElevenLabs Cloud │  │ SQLite Database  │  │ MCP Server       │
│                  │  │                  │  │ (Tools)          │
│ - Agent Logic    │──│ - Users          │──│ - add_to_list    │
│ - Tool Execution │  │ - Lists          │  │ - set_reminder   │
│ - Context Inject │  │ - Reminders      │  │ - save_note      │
│                  │  │ - Notes          │  │ - etc.           │
└──────────────────┘  │ - Conversations  │  └──────────────────┘
                      └────────┬─────────┘
                               │
                               ▼
                      ┌──────────────────┐
                      │ APScheduler      │──────▶ Reminder Calls/SMS
                      │ (Reminders)      │
                      └──────────────────┘
```

### Data Flow (SMS)

1. **User → Twilio**: User sends SMS to your Twilio number
2. **Twilio → Webhook**: Twilio calls `/webhooks/twilio/sms` with message
3. **Webhook → DB**: Fetch user context (lists, reminders, prior conversations)
4. **Webhook → ElevenLabs**: Start conversation with context as dynamic variables
5. **ElevenLabs → MCP**: Agent calls tools (add_to_list, set_reminder, etc.)
6. **MCP → DB**: Tools read/write to SQLite database
7. **ElevenLabs → Webhook**: Agent responds with text
8. **Webhook → Twilio → User**: Reply sent as SMS

## Features

### MCP Tools
- `add_to_list` - Add items to named lists
- `remove_from_list` - Remove items from lists
- `get_list` - Retrieve list contents
- `get_all_lists` - List all user's lists
- `find_item` - Find which lists contain an item (for disambiguation)
- `set_reminder` - Schedule a reminder with natural language time
- `list_reminders` - View pending reminders
- `cancel_user_reminder` - Cancel a pending reminder
- `save_note` - Store a note with optional tags
- `find_notes` - Search notes by content/tags
- `recent_notes` - Get most recent notes
- `save_context` - Save conversation context
- `get_context` - Retrieve prior context

### Reminder Scheduling
- Cross-platform scheduling via APScheduler (works on Windows, macOS, Linux)
- Natural language time parsing ("in 30 minutes", "tomorrow at 9am")
- ElevenLabs outbound call dispatch
- Twilio SMS failover
- Retry logic for failed deliveries

### Context Management
- Post-call webhooks save transcripts automatically
- Last 5 conversations injected via dynamic variables
- No client-side transcript management needed

## Installation

### Using uv (recommended)

```bash
# Clone the repository
git clone <your-repo-url>
cd daphne

# Install uv if you haven't already
# Windows (PowerShell)
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
# macOS/Linux
curl -LsSf https://astral.sh/uv/install.sh | sh

# Install dependencies and create virtual environment
uv sync

# With SMS failover support (Twilio)
uv sync --extra sms

# With development dependencies
uv sync --extra dev
```

### Using pip (alternative)

```bash
# Clone the repository
git clone <your-repo-url>
cd daphne

# Create virtual environment
python -m venv venv

# Activate (Windows)
.\venv\Scripts\activate
# Activate (macOS/Linux)
source venv/bin/activate

# Install dependencies
pip install -e .
```

## Memory architecture (Marvin + Graphiti stack)

Daphne uses a **tiered memory** model to balance cost and recall:

| Tier | What | Cost | When used |
|------|------|------|-----------|
| **1. Working memory** | SQLite key-value, injected into the prompt each turn | Free | Always visible; agent updates with `update_context` |
| **2. Local recall** | FAISS + SQLite FTS5, hybrid search with RRF merge | Cheap (embeddings only) | `local_recall` — recent conversations + evicted working memory |
| **3. Deep archive** | Graphiti knowledge graph (MCP) | Expensive | `deep_recall` / `archive_memory` — only when local recall is insufficient |

**Eviction:** When working memory key count exceeds `WORKING_MEMORY_EVICTION_THRESHOLD` (default 20), the oldest keys are moved to the local store and removed from working memory. This keeps the prompt lean while preserving context for `local_recall`. Monitor behavior; you can tune the threshold or evict count in code if needed.

**Hybrid merge:** Local recall combines SQLite FTS5 (keyword) and FAISS (vector) results using **Reciprocal Rank Fusion (RRF)**. Alternatives for future tuning: score weighting (e.g. 0.7 vector + 0.3 BM25), or vector-only with FTS as fallback. See `daphne/local_store.py` and agent instructions for the current strategy.

## Configuration

Create a `.env` file in the project root:

```env
# ElevenLabs Configuration (required)
ELEVENLABS_API_KEY=your_api_key_here
ELEVENLABS_AGENT_ID=your_agent_id_here
ELEVENLABS_WEBHOOK_SECRET=your_webhook_secret_here

# Authentication (recommended for production)
MCP_AUTH_TOKEN=your_mcp_bearer_token
ADMIN_TOKEN=your_admin_dashboard_token

# Database (optional, defaults to SQLite)
DATABASE_URL=sqlite+aiosqlite:///./daphne.db

# Twilio SMS Failover (optional)
TWILIO_ACCOUNT_SID=your_account_sid
TWILIO_AUTH_TOKEN=your_auth_token
TWILIO_PHONE_NUMBER=+1234567890

# Scheduler (optional)
REMINDER_CHECK_INTERVAL_SECONDS=30
REMINDER_RETRY_ATTEMPTS=3
```

## Running

### Start the MCP Server

```bash
# Using uv
uv run daphne

# Or directly
uv run python -m src.main
```

This starts both the FastMCP server and the reminder scheduler.

### Start the Webhook Server (separate process)

```bash
# Using uv
uv run daphne-webhooks

# Or with uvicorn directly
uv run uvicorn src.webhooks:app --host 0.0.0.0 --port 8080
```

## ElevenLabs Agent Setup

### 1. Configure MCP Tools

In your ElevenLabs agent settings, add the MCP server:

- **URL**: `https://your-domain.com/mcp`
- **Transport**: `Streamable HTTP`
- **Auth Header** (if `MCP_AUTH_TOKEN` set): `Authorization: Bearer your_token`

The server exposes all list, reminder, and note management tools.

### 2. Configure System Prompt

Use dynamic variables in your system prompt to include user context:

```
You are Daphne, a personal knowledge assistant.

User's current lists: {{ user_lists }}
Pending reminders: {{ pending_reminder_count }}
Prior context: {{ prior_context_summary }}

Help users manage their lists, set reminders, and store notes.
When removing items that might be in multiple lists, use find_item first to check.
```

### 3. Configure Post-Call Webhooks

In ElevenLabs Agents Platform Settings > Webhooks:

1. Enable **Post-call transcription webhook**
2. Set URL: `https://your-domain.com/webhooks/elevenlabs`
3. Copy the **webhook secret** to your `.env` as `ELEVENLABS_WEBHOOK_SECRET`

The webhook receives transcripts after each conversation, which are saved for context injection in future conversations.

## Twilio SMS Setup (Main Interface)

### 1. Create a Twilio Account

1. Sign up at [twilio.com](https://www.twilio.com)
2. Get your **Account SID** and **Auth Token** from the Console Dashboard
3. Purchase a phone number with SMS capability

### 2. Configure Environment Variables

```env
TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx
TWILIO_AUTH_TOKEN=your_auth_token_here
TWILIO_PHONE_NUMBER=+1234567890
```

### 3. Configure Webhook URL

In the Twilio Console:

1. Go to **Phone Numbers** → **Manage** → **Active Numbers**
2. Click your phone number
3. Under **Messaging Configuration**:
   - **A message comes in**: Webhook
   - **URL**: `https://your-domain.com/webhooks/twilio/sms`
   - **HTTP Method**: POST
4. Optionally set **Status callback URL**: `https://your-domain.com/webhooks/twilio/status`

### 4. Expose Your Server

For development, use Cloudflare Tunnel or ngrok:

```bash
# Using Cloudflare Tunnel (recommended)
cloudflared tunnel --url http://localhost:8080

# Or ngrok
ngrok http 8080
```

Then update the Twilio webhook URL with the public URL.

## API Reference

### Twilio SMS Endpoints

#### POST /webhooks/twilio/sms

Main SMS interface. Receives incoming SMS from Twilio, processes through ElevenLabs, returns response.

**Form Parameters (from Twilio):**
- `From`: Sender's phone number (E.164 format)
- `To`: Your Twilio number
- `Body`: Message text
- `MessageSid`: Unique message ID

**Response:** TwiML with reply message

#### POST /webhooks/twilio/status

Optional. Receives SMS delivery status callbacks.

**Form Parameters:**
- `MessageSid`: Message ID
- `MessageStatus`: Status (queued, sent, delivered, failed)
- `ErrorCode`: Error code if failed

### ElevenLabs Webhook Endpoints

#### POST /webhooks/elevenlabs

Receives all ElevenLabs webhooks (post_call_transcription, call_initiation_failure).

**Headers:**
- `ElevenLabs-Signature`: HMAC signature for verification

**Event Types:**
- `post_call_transcription`: Saves transcript for context
- `call_initiation_failure`: Logs failed outbound calls

### Other Endpoints

#### GET /health

Health check endpoint.

#### GET /admin

Admin dashboard showing all database content (users, lists, reminders, notes, conversations).

**Authentication:** Requires `ADMIN_TOKEN` if set. Access via:
- Login page: `/admin/login` (stores token in localStorage)
- Query param: `/admin?token=your_token`
- Header: `Authorization: Bearer your_token`

### Dynamic Variables

These are injected at conversation start via ElevenLabs dynamic variables:

| Variable | Type | Description |
|----------|------|-------------|
| `user_id` | string | User's unique identifier |
| `recent_conversations` | string | Last 5 conversation transcripts |
| `pending_reminder_count` | integer | Number of pending reminders |
| `user_lists` | string | Comma-separated list names |

## Database Schema

- **users** - User accounts (identified by external_id/phone)
- **lists** - Named lists belonging to users
- **list_items** - Items within lists
- **reminders** - Scheduled reminders with status tracking
- **notes** - Freeform notes with optional tags
- **conversation_contexts** - Saved context from prior conversations

## Development

### Project Structure

```
daphne/
├── src/
│   ├── __init__.py
│   ├── config.py           # Pydantic settings
│   ├── database.py         # SQLAlchemy models & queries
│   ├── server.py           # FastMCP server with tools
│   ├── scheduler.py        # APScheduler reminder dispatch
│   ├── elevenlabs_client.py # ElevenLabs SDK client
│   ├── webhooks.py         # FastAPI webhook + admin dashboard
│   └── main.py             # Entry point
├── docs/
│   └── system-prompt.md    # Recommended agent system prompt
├── pyproject.toml          # Project config & dependencies
├── README.md
└── .env
```

### Running in Development

```bash
# Run with auto-reload (webhook server)
uv run uvicorn src.webhooks:app --reload --port 8080

# Run MCP server
uv run python -m src.main
```

## Design Decisions

### Why SQLite?

- Simple setup, no external dependencies
- Sufficient for single-user or small-scale use
- Easy to migrate to PostgreSQL later (SQLAlchemy abstraction)

### Why APScheduler?

- Cross-platform (works on Windows without cron)
- Async support
- Can persist jobs to database
- Lightweight compared to Celery

### Why Separate Webhook Server?

- MCP and HTTP webhooks have different protocols
- Can scale independently
- Easier to deploy behind reverse proxy

## Deployment

For production deployment, see [deployment guide](docs/deployment.md) which covers:
- LXC container setup (Proxmox native)
- Systemd services for reliability
- Git-based deployment workflow
- Logging and monitoring

## Future Enhancements

- [x] ~~SMS interface via Twilio~~ Implemented!
- [x] ~~Multi-user authentication~~ Admin dashboard auth
- [ ] PostgreSQL support for production
- [ ] Vector search for semantic note retrieval
- [ ] LLM-powered conversation summarization
- [ ] Recurring reminders
- [ ] Rate limiting for webhook endpoints
- [ ] WhatsApp integration via Twilio

## License

MIT

