# Daphne Docker Stack

Run the full Daphne stack: FalkorDB + Graphiti MCP + Daphne SMS (web chat, Telnyx, reminders).

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────┐
│                        Docker Containers                                  │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────────────────────┐  │
│  │   FalkorDB   │  │ Graphiti MCP  │  │        Daphne SMS             │  │
│  │  (Graph DB)  │  │   (Memory)    │  │  Web chat + Telnyx + reminders │  │
│  │  6379, 3000  │  │   Port 8000   │  │        Port 8080              │  │
│  └──────────────┘  └──────────────┘  └──────────────────────────────┘  │
│         │                    │                         │                 │
│         └────────────────────┘                         │                 │
│              (FalkorDB storage)                        │                 │
│                                                        │                 │
│                        MCP protocol ←──────────────────┘                 │
│                    (Marvin agent uses Graphiti)                           │
└─────────────────────────────────────────────────────────────────────────┘
```

## Quick Start

### 1. Set Environment Variables

Create `.env` in the project root (or set in Dockge):

```bash
# Required
OPENAI_API_KEY=your_openai_api_key_here   # For Graphiti MCP
GOOGLE_API_KEY=your_google_api_key_here   # For Daphne (Marvin/Gemini)

# Optional - for SMS
TELNYX_API_KEY=
TELNYX_PHONE_NUMBER=

# Optional - for chat auth
CHAT_AUTH_SECRET=dev-secret-change-in-production
CHAT_ALLOWED_PHONES=+61412345678
```

### 2. Deploy

From the project root:

```bash
docker compose -f docker/docker-compose.yml up -d
```

Or with Dockge: create a stack, paste the contents of `docker-compose.yml`, set env vars, deploy.

### 3. Verify Services

```bash
# FalkorDB
redis-cli -p 6379 ping
# → PONG

# Graphiti MCP
curl http://localhost:8000/health
# → {"status": "ok"}

# Daphne SMS (web chat + API)
curl http://localhost:8080/health
# → {"status": "healthy", "service": "daphne-sms"}

# FalkorDB Browser UI
# → http://localhost:3000
```

### 4. Use Daphne

- **Web chat**: Open http://localhost:8080
- **Telnyx webhook**: Configure Telnyx to `https://your-domain/webhooks/telnyx`

## How It Works

Daphne SMS runs the Marvin agent (Gemini LLM) and connects to Graphiti MCP for knowledge graph memory. Users can chat via the web frontend or SMS (with Telnyx). Reminders and working memory are stored in SQLite (`reminders.db`, `memory.db`) in the `daphne_data` volume; both persist across container restarts.

## Environment Variables

### Graphiti MCP

| Variable | Required | Description |
|----------|----------|-------------|
| `OPENAI_API_KEY` | Yes | OpenAI API key for embeddings & LLM |
| `FALKORDB_DATABASE` | No | Database name (default: daphne) |
| `GRAPHITI_GROUP_ID` | No | Multi-tenancy namespace (default: daphne) |
| `SEMAPHORE_LIMIT` | No | Concurrency limit (default: 10) |

### Daphne SMS

| Variable | Required | Description |
|----------|----------|-------------|
| `GOOGLE_API_KEY` | Yes | Google API key for Marvin/Gemini |
| `GRAPHITI_MCP_URL` | No | MCP server URL (default: http://graphiti-mcp:8000/mcp in Docker) |
| `TELNYX_API_KEY` | For SMS | Telnyx API key |
| `TELNYX_PHONE_NUMBER` | For SMS | Telnyx number (E.164) |
| `CHAT_AUTH_SECRET` | Prod | Secret for signing auth tokens |
| `CHAT_ALLOWED_PHONES` | Prod | Comma-separated whitelist (E.164) |
| `DATA_DIR` | No | Where to store SQLite DBs (default: /data in Docker via volume) |

## Troubleshooting

### Daphne SMS can't reach Graphiti

```bash
docker logs daphne-sms
# Check GRAPHITI_MCP_URL is http://graphiti-mcp:8000/mcp (service name, not localhost)
```

### "OPENAI_API_KEY not set"

Graphiti MCP requires it. Set in `.env` or Dockge environment variables.

### Webhook not receiving SMS

1. Configure Telnyx messaging profile with webhook URL: `https://your-domain/webhooks/telnyx`
2. Ensure `TELNYX_API_KEY` and `TELNYX_PHONE_NUMBER` are set

## Data Management

### Volumes

| Volume | Contents |
|--------|----------|
| `falkordb_data` | FalkorDB graph (Graphiti archival memory) |
| `daphne_data` | reminders.db, memory.db (SQLite) |

### Backup FalkorDB

```bash
docker run --rm \
  -v daphne_falkordb_data:/data \
  -v $(pwd):/backup \
  alpine tar czf /backup/falkordb-backup.tar.gz -C /data .
```

### Backup Daphne data (reminders + working memory)

```bash
docker run --rm \
  -v daphne_daphne_data:/data \
  -v $(pwd):/backup \
  alpine tar czf /backup/daphne-data-backup.tar.gz -C /data .
```

### Restore FalkorDB

```bash
docker run --rm \
  -v daphne_falkordb_data:/data \
  -v $(pwd):/backup \
  alpine tar xzf /backup/falkordb-backup.tar.gz -C /data
```

### Clear Data

```bash
docker compose -f docker/docker-compose.yml down
docker volume rm daphne_falkordb_data daphne_daphne_data
docker compose -f docker/docker-compose.yml up -d
```
