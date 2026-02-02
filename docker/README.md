# Daphne Docker Stack - Graphiti + FalkorDB

Run Daphne's knowledge graph backend with Docker using Graphiti and FalkorDB.

## Architecture

```
┌─────────────────────────────────────────────────────────────┐
│                     Docker Containers                        │
│  ┌─────────────────┐  ┌─────────────────┐                   │
│  │    FalkorDB     │  │  Graphiti MCP   │                   │
│  │   (Graph DB)    │  │    Server       │                   │
│  │  Ports 6379,    │  │   Port 8000     │                   │
│  │      3000       │  │                 │                   │
│  └─────────────────┘  └─────────────────┘                   │
└─────────────────────────────────────────────────────────────┘
                              │
                              │ Native MCP (via MCPToolset)
                              ▼
┌─────────────────────────────────────────────────────────────┐
│                    Daphne ADK Agent                          │
│                (Your machine / Python)                       │
│                                                              │
│  Uses Gemini for LLM + Graphiti MCP for knowledge graph     │
│  Connected via google.adk.tools.mcp_tool.MCPToolset         │
└─────────────────────────────────────────────────────────────┘
```

## Quick Start

### 1. Set Environment Variables

In Dockge, add this environment variable:

```
OPENAI_API_KEY=your_openai_api_key_here
```

### 2. Deploy with Dockge

1. Create a new stack named "daphne-graphiti"
2. Paste the contents of `docker-compose.yml`
3. Add `OPENAI_API_KEY` in environment variables
4. Deploy!

### 3. Verify Services

```bash
# Check FalkorDB
redis-cli -p 6379 ping
# Should return: PONG

# Check Graphiti MCP Server
curl http://localhost:8000/health
# Should return: {"status": "ok"}

# Access FalkorDB Browser UI
# Open http://localhost:3000
```

### 4. Run the ADK Agent

```bash
cd daphne  # Project root

# Sync dependencies
uv sync

# Set your Google API key for Gemini (agent LLM)
export GOOGLE_API_KEY=your_google_api_key

# Run with ADK web interface
uv run adk web --port 8080

# Open http://localhost:8080
```

## How It Works

### Native MCP Integration

The agent uses ADK's native `MCPToolset` to connect to Graphiti:

```python
from google.adk.tools.mcp_tool import MCPToolset, SseServerParams

tools, _ = await MCPToolset.from_server(
    connection_params=SseServerParams(url="http://localhost:8000/mcp/")
)
```

This is cleaner than HTTP wrappers - ADK handles the MCP protocol natively.

### Available Tools (from Graphiti MCP)

| Tool | Description |
|------|-------------|
| `add_episode` | Add a memory/conversation to the knowledge graph |
| `search_facts` | Search for facts (relationships between entities) |
| `search_nodes` | Search for entities (people, places, things) |
| `get_episodes` | Get recent episodes/memories |
| `delete_episode` | Remove an episode |
| `get_status` | Check server status |

### Episodic Memory Model

Instead of CRUD operations, you add "episodes" and Graphiti handles the rest:

```
User: "My son Judah loves Winnie the Pooh"
  ↓
add_episode(content="User's son Judah loves Winnie the Pooh")
  ↓
Graphiti extracts:
  - Entity: Judah (type: person)
  - Entity: Winnie the Pooh (type: movie)
  - Relationship: Judah LOVES Winnie the Pooh
  - Relationship: User HAS_CHILD Judah
```

## Environment Variables

### Docker Stack (Graphiti MCP Server)

| Variable | Required | Description |
|----------|----------|-------------|
| `OPENAI_API_KEY` | Yes | OpenAI API key for embeddings & LLM |
| `FALKORDB_DATABASE` | No | Database name (default: daphne) |
| `GRAPHITI_GROUP_ID` | No | Multi-tenancy namespace (default: daphne) |
| `SEMAPHORE_LIMIT` | No | Concurrency limit (default: 10) |

### ADK Agent (Your Machine)

| Variable | Required | Description |
|----------|----------|-------------|
| `GOOGLE_API_KEY` | Yes | Google API key for Gemini (agent LLM) |
| `GRAPHITI_MCP_URL` | No | MCP server URL (default: http://localhost:8000/mcp/) |
| `GRAPHITI_GROUP_ID` | No | Override group ID |

## Troubleshooting

### MCP Connection Failed

```bash
# Ensure Graphiti MCP server is running
docker ps | grep graphiti

# Check logs
docker logs daphne-graphiti-mcp

# Test MCP endpoint
curl http://localhost:8000/mcp/
```

### "OPENAI_API_KEY not set"

The Graphiti MCP server requires an OpenAI API key. Set it in Dockge's environment variables.

### Agent Can't Find Tools

The agent loads tools dynamically from the MCP server. Ensure:
1. Graphiti MCP server is running on port 8000
2. `GRAPHITI_MCP_URL` is correct (default: http://localhost:8000/mcp/)

## Data Management

### Backup

```bash
docker run --rm \
  -v daphne-graphiti_falkordb_data:/data \
  -v $(pwd):/backup \
  alpine tar czf /backup/falkordb-backup.tar.gz -C /data .
```

### Restore

```bash
docker run --rm \
  -v daphne-graphiti_falkordb_data:/data \
  -v $(pwd):/backup \
  alpine tar xzf /backup/falkordb-backup.tar.gz -C /data
```

### Clear Data

```bash
docker-compose down
docker volume rm daphne-graphiti_falkordb_data
docker-compose up -d
```
