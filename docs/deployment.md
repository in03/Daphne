# Deployment Guide

This guide covers deploying Daphne to a Linux server with systemd services.

## Overview

- **Two Services**: MCP server + Webhook server
- **Neo4j**: Graph database (can be local or remote)
- **Systemd**: Process management, auto-restart, logging
- **Install Script**: Automates most setup

## Quick Start

```bash
# Clone the repo
git clone https://github.com/your-username/daphne.git
cd daphne

# Run installer (as root)
sudo ./scripts/install-service.sh

# Edit configuration
sudo nano /opt/daphne/.env

# Start services
sudo systemctl start daphne daphne-webhooks

# Enable on boot
sudo systemctl enable daphne daphne-webhooks
```

## Prerequisites

### Neo4j

Daphne requires a Neo4j database. Options:

**Option 1: Local Neo4j (recommended for self-hosting)**

```bash
# Ubuntu/Debian
wget -O - https://debian.neo4j.com/neotechnology.gpg.key | sudo apt-key add -
echo 'deb https://debian.neo4j.com stable latest' | sudo tee /etc/apt/sources.list.d/neo4j.list
sudo apt update
sudo apt install neo4j

# Start and enable
sudo systemctl start neo4j
sudo systemctl enable neo4j

# Set password (default user: neo4j)
cypher-shell -u neo4j -p neo4j
# You'll be prompted to change the password
```

**Option 2: Neo4j Aura (managed cloud)**

1. Create free account at https://neo4j.com/cloud/aura/
2. Create a database
3. Use the connection URI in your `.env`

### ElevenLabs

1. Create account at https://elevenlabs.io
2. Create a Conversational AI agent
3. Get API key and Agent ID
4. Configure MCP server URL in agent settings

### Twilio (for SMS)

1. Create account at https://www.twilio.com
2. Get a phone number
3. Configure webhook URL: `https://your-domain.com/webhooks/twilio/sms`

## Manual Installation

If you prefer not to use the install script:

### 1. Create Service User

```bash
sudo useradd --system --no-create-home --shell /bin/false daphne
sudo mkdir -p /opt/daphne
```

### 2. Copy Files

```bash
sudo cp -r src pyproject.toml uv.lock /opt/daphne/
```

### 3. Create Virtual Environment

```bash
cd /opt/daphne

# Using uv (recommended)
curl -LsSf https://astral.sh/uv/install.sh | sh
uv venv .venv
uv pip install -e .

# Or using pip
python3 -m venv .venv
.venv/bin/pip install -e .
```

### 4. Create Configuration

```bash
sudo nano /opt/daphne/.env
```

Required variables:
```bash
# ElevenLabs
ELEVENLABS_API_KEY=your_api_key
ELEVENLABS_AGENT_ID=your_agent_id

# Neo4j
NEO4J_URI=bolt://localhost:7687
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=your_password
NEO4J_DATABASE=neo4j

# Servers
MCP_SERVER_HOST=0.0.0.0
MCP_SERVER_PORT=8000
WEBHOOK_HOST=0.0.0.0
WEBHOOK_PORT=8001

# Twilio (optional)
TWILIO_ACCOUNT_SID=your_sid
TWILIO_AUTH_TOKEN=your_token
TWILIO_PHONE_NUMBER=+1234567890
```

### 5. Install Systemd Services

```bash
sudo cp scripts/daphne.service /etc/systemd/system/
sudo cp scripts/daphne-webhooks.service /etc/systemd/system/
sudo systemctl daemon-reload
```

### 6. Set Permissions

```bash
sudo chown -R daphne:daphne /opt/daphne
```

## Service Management

### Start/Stop

```bash
# Start
sudo systemctl start daphne
sudo systemctl start daphne-webhooks

# Stop
sudo systemctl stop daphne
sudo systemctl stop daphne-webhooks

# Restart
sudo systemctl restart daphne daphne-webhooks
```

### Enable on Boot

```bash
sudo systemctl enable daphne daphne-webhooks
```

### Check Status

```bash
sudo systemctl status daphne
sudo systemctl status daphne-webhooks
```

### View Logs

```bash
# Follow logs
sudo journalctl -u daphne -f
sudo journalctl -u daphne-webhooks -f

# Last 100 lines
sudo journalctl -u daphne -n 100

# Since last boot
sudo journalctl -u daphne -b

# Both services
sudo journalctl -u daphne -u daphne-webhooks -f
```

## Updating

```bash
cd /path/to/daphne-repo
git pull

# Re-run installer to update files
sudo ./scripts/install-service.sh

# Or manually copy and restart
sudo cp -r src /opt/daphne/
sudo systemctl restart daphne daphne-webhooks
```

## Network Configuration

### Ports

| Service | Default Port | Purpose |
|---------|--------------|---------|
| daphne | 8000 | MCP server (for ElevenLabs agent) |
| daphne-webhooks | 8001 | Webhook server (Twilio SMS, ElevenLabs callbacks) |
| neo4j | 7687 | Bolt protocol |
| neo4j | 7474 | HTTP (browser UI) |

### Firewall

```bash
# Using ufw
sudo ufw allow 8000/tcp  # MCP server
sudo ufw allow 8001/tcp  # Webhook server

# Neo4j (if remote access needed)
sudo ufw allow 7687/tcp
sudo ufw allow 7474/tcp
```

### Reverse Proxy (Nginx)

```nginx
# /etc/nginx/sites-available/daphne
server {
    listen 80;
    server_name daphne.yourdomain.com;

    # Webhook server (Twilio, ElevenLabs callbacks)
    location /webhooks {
        proxy_pass http://localhost:8001;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    # MCP server (ElevenLabs agent connection)
    location /mcp {
        proxy_pass http://localhost:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
    
    # Admin dashboard
    location /admin {
        proxy_pass http://localhost:8001;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }
}
```

Enable with SSL:
```bash
sudo ln -s /etc/nginx/sites-available/daphne /etc/nginx/sites-enabled/
sudo certbot --nginx -d daphne.yourdomain.com
sudo systemctl reload nginx
```

## Backup

### Neo4j Backup

```bash
# Stop Neo4j
sudo systemctl stop neo4j

# Backup data directory
sudo tar -czf neo4j-backup-$(date +%Y%m%d).tar.gz /var/lib/neo4j/data

# Restart
sudo systemctl start neo4j
```

For online backups, use `neo4j-admin backup` (Enterprise) or neo4j-dump (Community).

## Troubleshooting

### Service Won't Start

```bash
# Check logs
sudo journalctl -u daphne -n 50 --no-pager

# Test manually
cd /opt/daphne
sudo -u daphne .venv/bin/daphne
```

### Connection to Neo4j Failed

```bash
# Check Neo4j is running
sudo systemctl status neo4j

# Test connection
cypher-shell -u neo4j -p your_password

# Check .env credentials
cat /opt/daphne/.env | grep NEO4J
```

### Permission Issues

```bash
# Reset ownership
sudo chown -R daphne:daphne /opt/daphne

# Check service is running as correct user
ps aux | grep daphne
```

### Port Already in Use

```bash
# Find what's using the port
sudo ss -tulpn | grep 8000
sudo ss -tulpn | grep 8001

# Kill the process if needed
sudo kill <PID>
```

## Uninstalling

```bash
sudo ./scripts/uninstall-service.sh
```

This will:
1. Stop and disable services
2. Remove systemd service files
3. Optionally remove `/opt/daphne` and the service user

Neo4j and its data are not touched.

## Proxmox LXC Notes

If deploying to a Proxmox LXC container:

1. Use Ubuntu 22.04 or Debian 12 template
2. Allocate at least 2GB RAM (Neo4j is memory-hungry)
3. Neo4j may need nesting enabled for some operations:
   ```bash
   # On Proxmox host
   pct set <vmid> -features nesting=1
   ```
4. Consider running Neo4j on a separate LXC or on the Proxmox host

## Docker Alternative

See `scripts/docker-compose.yml` for a containerized deployment option (includes Neo4j).
