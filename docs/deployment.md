# Deployment Guide

This guide covers deploying Daphne to a Proxmox LXC container with systemd services for production-like reliability.

## Overview

- **LXC Container**: Lightweight, native to Proxmox
- **Systemd Services**: Process management, auto-restart, logging
- **Git-based Deployment**: Simple `git pull` to update
- **Two Services**: MCP server + Webhook server

## Setup

### 1. Create LXC Container

In Proxmox:
1. Create new LXC container (Ubuntu 22.04 or Debian 12 recommended)
2. Allocate resources (1GB RAM, 2 CPU cores minimum)
3. Set network bridge
4. Start container

### 2. Initial Setup

```bash
# SSH into container
ssh root@<container-ip>

# Update system
apt update && apt upgrade -y

# Install dependencies
apt install -y python3 python3-pip python3-venv git

# Install uv (recommended) or use pip
curl -LsSf https://astral.sh/uv/install.sh | sh
source $HOME/.cargo/env

# Create app user (optional but recommended)
adduser --disabled-password --gecos "" daphne
su - daphne

# Clone repository
git clone https://github.com/your-username/Daphne.git /home/daphne/daphne
cd /home/daphne/daphne

# Create .env file
cp .env.example .env
nano .env  # Edit with your config
```

### 3. Install Application

```bash
# Install dependencies
uv sync

# Or with pip
python3 -m venv venv
source venv/bin/activate
pip install -e .
```

### 4. Create Systemd Services

Create service files:

**`/etc/systemd/system/daphne-mcp.service`**
```ini
[Unit]
Description=Daphne MCP Server
After=network.target

[Service]
Type=simple
User=daphne
WorkingDirectory=/home/daphne/daphne
Environment="PATH=/home/daphne/daphne/.venv/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=/home/daphne/daphne/.venv/bin/python -m src.main
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

# Environment variables (or use .env file)
# EnvironmentFile=/home/daphne/daphne/.env

[Install]
WantedBy=multi-user.target
```

**`/etc/systemd/system/daphne-webhooks.service`**
```ini
[Unit]
Description=Daphne Webhook Server
After=network.target

[Service]
Type=simple
User=daphne
WorkingDirectory=/home/daphne/daphne
Environment="PATH=/home/daphne/daphne/.venv/bin:/usr/local/bin:/usr/bin:/bin"
ExecStart=/home/daphne/daphne/.venv/bin/python -m src.webhooks
Restart=always
RestartSec=10
StandardOutput=journal
StandardError=journal

# Environment variables (or use .env file)
# EnvironmentFile=/home/daphne/daphne/.env

[Install]
WantedBy=multi-user.target
```

If using `uv`:
```ini
ExecStart=/home/daphne/.local/bin/uv run daphne
# or
ExecStart=/home/daphne/daphne/.venv/bin/daphne
```

### 5. Enable and Start Services

```bash
# Reload systemd
systemctl daemon-reload

# Enable services (start on boot)
systemctl enable daphne-mcp.service
systemctl enable daphne-webhooks.service

# Start services
systemctl start daphne-mcp.service
systemctl start daphne-webhooks.service

# Check status
systemctl status daphne-mcp.service
systemctl status daphne-webhooks.service
```

## Deployment Workflow

### Update Application

```bash
cd /home/daphne/daphne
git pull
# If dependencies changed:
uv sync  # or: source venv/bin/activate && pip install -e .
systemctl restart daphne-mcp.service
systemctl restart daphne-webhooks.service
```

### View Logs

```bash
# View logs
journalctl -u daphne-mcp.service -f
journalctl -u daphne-webhooks.service -f

# View last 100 lines
journalctl -u daphne-mcp.service -n 100

# View logs since boot
journalctl -u daphne-mcp.service -b
```

### Monitor Services

```bash
# Check status
systemctl status daphne-mcp.service
systemctl status daphne-webhooks.service

# Check if running
systemctl is-active daphne-mcp.service
systemctl is-active daphne-webhooks.service

# Restart services
systemctl restart daphne-mcp.service
systemctl restart daphne-webhooks.service
```

## Network Configuration

### Expose Ports (if needed)

In Proxmox container config:
- Port 8000 → MCP server
- Port 8080 → Webhook server

Or use reverse proxy (nginx/caddy) in container or host.

### Firewall (if using ufw)

```bash
ufw allow 8000/tcp  # MCP server
ufw allow 8080/tcp  # Webhook server
```

## Reverse Proxy (Optional)

### Nginx Example

```nginx
# /etc/nginx/sites-available/daphne
server {
    listen 80;
    server_name daphne.yourdomain.com;

    location /mcp {
        proxy_pass http://localhost:8000;
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
    }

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

## Development vs Production

### Development (with reload)

For development, you can run services manually with reload:

```bash
# Terminal 1
cd /home/daphne/daphne
source .venv/bin/activate  # or use uv
DAPHNE_RELOAD=1 python -m src.main

# Terminal 2
cd /home/daphne/daphne
source .venv/bin/activate
python -m src.webhooks  # reload enabled by default
```

Or create separate dev services that use reload.

### Production (systemd)

Systemd services run without reload for stability.

## Backup

### Database Backup

```bash
# Create backup script
cat > /home/daphne/backup-db.sh << 'EOF'
#!/bin/bash
BACKUP_DIR=/home/daphne/backups
mkdir -p $BACKUP_DIR
cp /home/daphne/daphne/daphne.db $BACKUP_DIR/daphne-$(date +%Y%m%d-%H%M%S).db
# Keep last 7 days
find $BACKUP_DIR -name "daphne-*.db" -mtime +7 -delete
EOF

chmod +x /home/daphne/backup-db.sh

# Add to crontab
crontab -e
# Add: 0 2 * * * /home/daphne/backup-db.sh
```

## Troubleshooting

### Service won't start

```bash
# Check logs
journalctl -u daphne-mcp.service -n 50
journalctl -u daphne-webhooks.service -n 50

# Check if port is in use
netstat -tulpn | grep -E '8000|8080'

# Test manually
cd /home/daphne/daphne
source .venv/bin/activate
python -m src.main  # Should show errors
```

### Permission issues

```bash
# Ensure user owns directory
chown -R daphne:daphne /home/daphne/daphne

# Check file permissions
ls -la /home/daphne/daphne
```

### Database issues

```bash
# Check database file
ls -lh /home/daphne/daphne/daphne.db

# Check permissions
chmod 644 /home/daphne/daphne/daphne.db
```

## Alternative: Docker Compose (Simpler Container Option)

If you prefer containers but want simplicity:

**`docker-compose.yml`**
```yaml
version: '3.8'

services:
  daphne-mcp:
    build: .
    command: python -m src.main
    ports:
      - "8000:8000"
    env_file:
      - .env
    volumes:
      - ./daphne.db:/app/daphne.db
    restart: unless-stopped

  daphne-webhooks:
    build: .
    command: python -m src.webhooks
    ports:
      - "8080:8080"
    env_file:
      - .env
    volumes:
      - ./daphne.db:/app/daphne.db
    restart: unless-stopped
```

But LXC + systemd is more native to Proxmox and gives better visibility.
