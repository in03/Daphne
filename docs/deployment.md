# Deployment Guide

Deploy Daphne using Docker. See [`../docker/README.md`](../docker/README.md) for the full Docker stack documentation.

## Architecture

```
┌─────────────────────────────────────────────────────────────────────────┐
│                        Docker Containers                                  │
│  ┌──────────────┐  ┌──────────────┐  ┌──────────────────────────────┐  │
│  │   FalkorDB   │  │ Graphiti MCP  │  │        Daphne SMS             │  │
│  │  (Graph DB)  │  │ (Archival     │  │  Web chat + Telnyx + reminders │  │
│  │  6379, 3000  │  │  Memory)     │  │        Port 8080              │  │
│  └──────────────┘  └──────────────┘  └──────────────────────────────┘  │
│         │                    │                         │                 │
│         └────────────────────┘                         │                 │
│              (FalkorDB storage)                        │                 │
│                                                        │                 │
│                        MCP protocol ←──────────────────┘                 │
│                    (Marvin agent uses Graphiti)                           │
│                                                        │                 │
│  Daphne SMS data volume (persistent):                                     │
│    - reminders.db (SQLite)                                                │
│    - memory.db (SQLite, working memory)                                   │
└─────────────────────────────────────────────────────────────────────────┘
```

## Quick Start

```bash
# Clone
git clone https://github.com/your-username/daphne.git
cd daphne

# Create .env with OPENAI_API_KEY and GOOGLE_API_KEY (see docker/README.md for full list)
# Edit .env

# Deploy
docker compose -f docker/docker-compose.yml up -d
```

## Data Persistence

The `daphne_data` volume persists:
- **reminders.db** — Pending reminders and onboarding state
- **memory.db** — Working memory (per-user context)

Both are stored in `/data` inside the container. The volume survives container restarts.

### Backup Daphne data (reminders + working memory)

```bash
docker run --rm \
  -v daphne_daphne_data:/data \
  -v $(pwd):/backup \
  alpine tar czf /backup/daphne-data-backup.tar.gz -C /data .
```

### Restore

```bash
docker run --rm \
  -v daphne_daphne_data:/data \
  -v $(pwd):/backup \
  alpine tar xzf /backup/daphne-data-backup.tar.gz -C /data
```

## Existing Instances (Upgrade Path)

If you were previously running Daphne without the `daphne_data` volume:

1. **First run with new compose**: A fresh `memory.db` is created. `reminders.db` was ephemeral before, so it starts empty.
2. **Reminders**: Any previous reminders were lost on container restart; no migration needed.
3. **Graphiti/FalkorDB**: Unchanged. Your archived memories remain in the graph.

For new deployments, the volume is created automatically; both DBs persist from the start.
