# Graphiti Setup Guide

## Environment Variables

### For Graphiti MCP Server (Docker Container)

**Required:**
- `OPENAI_API_KEY` - Your OpenAI API key

**Optional:**
- `FALKORDB_URI` - Default: `redis://falkordb:6379`
- `FALKORDB_DATABASE` - Default: `daphne`
- `GRAPHITI_GROUP_ID` - Default: `daphne`
- `SEMAPHORE_LIMIT` - Default: `10`

### For ADK Agent (Your Machine)

**Required:**
- `GOOGLE_API_KEY` - Your Google API key for Gemini (agent LLM)

**Optional:**
- `GRAPHITI_MCP_URL` - Default: `http://localhost:8000/mcp/`
- `GRAPHITI_GROUP_ID` - Override group ID (default: `daphne`)

## Fixing the OpenAI API Key Issue

### Option 1: Set in Dockge (Recommended)

1. In Dockge, go to your stack's **Environment Variables** section
2. Add: `OPENAI_API_KEY` = `your_key_here`
3. Redeploy the stack

### Option 2: Use config.yaml File

If Dockge isn't passing environment variables correctly:

1. **Copy `config.yaml` to your Docker host** (where Dockge runs)
   ```bash
   # On your Docker host (LXC)
   mkdir -p /path/to/daphne/docker
   # Copy config.yaml there
   ```

2. **Edit `docker-compose.yml`** in Dockge to uncomment the volume mount:
   ```yaml
   volumes:
     - ./config.yaml:/app/mcp/config/config.yaml:ro
   ```

3. **Add OPENAI_API_KEY to config.yaml** (or keep it as env var)

4. Redeploy

### Option 3: Direct Docker Run (Testing)

```bash
docker run -d \
  -p 8000:8000 \
  -e OPENAI_API_KEY=your_key \
  -e FALKORDB_URI=redis://falkordb:6379 \
  zepai/knowledge-graph-mcp:standalone
```

## Entity Types: Defaults vs Custom

### Should You Customize Entity Types?

**Short answer: Defaults are fine for your use case.**

### Why?

**Lists are relationships, not entity types:**

- ❌ **Wrong thinking**: "I need a WatchList entity type"
- ✅ **Right thinking**: "User WATCHES Movie" (relationship)

Graphiti will automatically extract:
- **Entities**: "User" (person), "Shrek" (movie/document)
- **Relationship**: User WATCHES Shrek

This creates your "watch list" naturally - it's just all entities connected via the WATCH relationship.

### When to Customize Entity Types

Only if you need domain-specific entities like:
- "MedicalCondition" for health apps
- "LegalCase" for law firms
- "Recipe" for cooking apps

For personal knowledge graphs (people, movies, places, tasks), **defaults are perfect**.

## Verifying Setup

### 1. Check Graphiti MCP Server

```bash
# Health check
curl http://localhost:8000/health

# Should return: {"status": "ok"}
```

### 2. Check ADK Agent Connection

The agent will automatically connect when you run:
```bash
uv run adk web --port 8080
```

It uses `MCPToolset` which connects to `GRAPHITI_MCP_URL` (default: `http://localhost:8000/mcp/`).

### 3. Test Tools

Once the agent is running, you should see Graphiti's tools available:
- `add_episode`
- `search_facts`
- `search_nodes`
- `get_episodes`
- etc.

## Troubleshooting

### "OPENAI_API_KEY not set" Error

**Check:**
1. Is `OPENAI_API_KEY` set in Dockge's environment variables?
2. Did you redeploy after adding it?
3. Check container logs: `docker logs daphne-graphiti-mcp`

**Solution:**
- Use Option 2 (config.yaml) if Dockge env vars aren't working
- Or manually set it in the container: `docker exec -e OPENAI_API_KEY=your_key daphne-graphiti-mcp ...`

### ADK Can't Connect to MCP

**Check:**
1. Is Graphiti MCP running? `docker ps | grep graphiti`
2. Is port 8000 accessible? `curl http://localhost:8000/health`
3. Is `GRAPHITI_MCP_URL` correct? (default should work)

**Solution:**
- Ensure Graphiti container is running
- Check firewall/network if on remote host
- Verify `GRAPHITI_MCP_URL` matches your setup
