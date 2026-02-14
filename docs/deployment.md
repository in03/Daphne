# Deployment Guide

Deploy Daphne to a Linux server (or Proxmox LXC) with a single systemd service.

## Architecture

One service (`daphne-sms`) runs everything:
- **Web chat** frontend (brutalist, mobile PWA)
- **Telnyx SMS** webhooks
- **Reminder scheduler** (SQLite-backed, dispatches via Marvin + Telnyx)

External dependency: **Graphiti MCP server** (runs separately, e.g. Docker on same host).

```
┌──────────────────────────────────────────┐
│  daphne.service (port 8080)              │
│                                          │
│  ├── GET /          → chat frontend      │
│  ├── POST /auth     → phone auth         │
│  ├── POST /chat     → agent conversation │
│  ├── POST /webhooks/telnyx               │
│  └── reminder scheduler (background)     │
│                                          │
│  SQLite: daphne.db (reminders, onboarding, working_memory, local_chunks) │
└──────────────┬───────────────────────────┘
               │
               ▼
┌──────────────────────────────────────────┐
│  Graphiti MCP Server (port 8082)         │
│  (Docker or standalone)                  │
└──────────────────────────────────────────┘
```

## Quick Start

```bash
# Clone the repo
git clone https://github.com/your-username/daphne.git
cd daphne

# Run installer (as root)
sudo ./scripts/install-service.sh

# Edit configuration
sudo nano /opt/daphne/.env

# Start service
sudo systemctl start daphne

# Enable on boot
sudo systemctl enable daphne
```

## Prerequisites

### Graphiti MCP Server

Daphne uses Graphiti for knowledge graph memory. See the `docker/` folder for a ready-made Docker Compose setup, or run it separately.

The key config variable:
```
GRAPHITI_MCP_URL=http://localhost:8082/mcp
```

### Google AI API Key

Required for Marvin/Gemini:
```
GOOGLE_API_KEY=your_key_here
```

### Telnyx (optional, for SMS)

1. Create account at https://telnyx.com
2. Buy a messaging-enabled phone number
3. Create a messaging profile, set webhook URL: `https://your-domain.com/webhooks/telnyx`
4. Create an API key

## Manual Installation

### 1. Copy Files

```bash
sudo mkdir -p /opt/daphne
sudo cp -r daphne pyproject.toml uv.lock README.md /opt/daphne/
```

### 2. Install Dependencies

```bash
cd /opt/daphne

# Install uv if needed
curl -LsSf https://astral.sh/uv/install.sh | sh

# Sync (includes Telnyx/FastAPI extras)
uv sync --extra sms
```

### 3. Configure

```bash
sudo nano /opt/daphne/.env
```

Required:
```bash
GOOGLE_API_KEY=your_google_api_key
GRAPHITI_MCP_URL=http://localhost:8082/mcp

# Server
SMS_WEBHOOK_HOST=0.0.0.0
SMS_WEBHOOK_PORT=8080
```

Optional:
```bash
# Telnyx SMS
TELNYX_API_KEY=KEYxxxxxxxxxxxxxx
TELNYX_PHONE_NUMBER=+1234567890

# Chat frontend auth
CHAT_AUTH_SECRET=a-long-random-string
CHAT_ALLOWED_PHONES=+61412345678,+61498765432
```

### 4. Install Systemd Service

```bash
sudo cp scripts/daphne.service /etc/systemd/system/
sudo systemctl daemon-reload
```

## Service Management

```bash
# Start / stop / restart
sudo systemctl start daphne
sudo systemctl stop daphne
sudo systemctl restart daphne

# Enable on boot
sudo systemctl enable daphne

# Status
sudo systemctl status daphne

# Logs (follow)
sudo journalctl -u daphne -f

# Last 100 lines
sudo journalctl -u daphne -n 100
```

Or use the helper script:
```bash
sudo ./scripts/deploy.sh status
sudo ./scripts/deploy.sh logs
sudo ./scripts/deploy.sh restart
```

## Updating

```bash
sudo ./scripts/update.sh
```

This pulls latest code, copies files (preserving `.env`), syncs deps, and restarts.

## Network

| Service | Default Port | Purpose |
|---------|-------------|---------|
| daphne  | 8080        | Chat frontend + Telnyx webhooks + API |

### Reverse Proxy (Nginx)

```nginx
server {
    listen 80;
    server_name daphne.yourdomain.com;

    location / {
        proxy_pass http://localhost:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

Add SSL:
```bash
sudo certbot --nginx -d daphne.yourdomain.com
```

## Proxmox LXC Notes

1. Use Ubuntu 22.04+ or Debian 12 template
2. 1GB RAM is sufficient (no Neo4j — Graphiti runs separately)
3. If Graphiti MCP runs on the same Proxmox host, use the host IP in `GRAPHITI_MCP_URL`
4. For ngrok/Cloudflare Tunnel access during dev:
   ```bash
   # From your dev machine
   ngrok http --url=your-subdomain.ngrok-free.dev 8080
   ```

## Uninstalling

```bash
sudo ./scripts/uninstall-service.sh
```

Stops the service, removes the systemd unit. Optionally removes `/opt/daphne`.
Graphiti MCP and its data are not touched.
