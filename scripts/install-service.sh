#!/bin/bash
set -e

# Daphne Service Installer (Marvin + Graphiti branch)
# Run as root: sudo ./scripts/install-service.sh
#
# This installs a single service (daphne-sms) that handles:
# - Twilio SMS webhooks
# - Web chat frontend
# - Reminder scheduler
#
# Prerequisites:
# - Graphiti MCP server running (see docker/ folder)
# - uv (installed automatically if missing)

INSTALL_DIR="/opt/daphne"

echo "=== Daphne Service Installer ==="
echo ""

# Check if running as root
if [[ $EUID -ne 0 ]]; then
   echo "This script must be run as root (sudo ./install-service.sh)"
   exit 1
fi

# Check for uv
if ! command -v uv &> /dev/null; then
    echo "Installing uv..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="$HOME/.local/bin:$PATH"
fi

# Create install directory
echo "Setting up $INSTALL_DIR..."
mkdir -p "$INSTALL_DIR"

# Locate project files
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

# Backup existing .env if present
if [[ -f "$INSTALL_DIR/.env" ]]; then
    echo "Backing up existing .env..."
    cp "$INSTALL_DIR/.env" "$INSTALL_DIR/.env.backup"
fi

echo "Copying project files from $PROJECT_DIR..."
cp -r "$PROJECT_DIR/daphne" "$INSTALL_DIR/"
cp "$PROJECT_DIR/pyproject.toml" "$INSTALL_DIR/"
cp "$PROJECT_DIR/README.md" "$INSTALL_DIR/"
cp "$PROJECT_DIR/uv.lock" "$INSTALL_DIR/" 2>/dev/null || true

# Restore .env if it was backed up
if [[ -f "$INSTALL_DIR/.env.backup" ]]; then
    echo "Restoring existing .env..."
    mv "$INSTALL_DIR/.env.backup" "$INSTALL_DIR/.env"
fi

# Create .env if doesn't exist
if [[ ! -f "$INSTALL_DIR/.env" ]]; then
    echo "Creating .env template..."
    cat > "$INSTALL_DIR/.env" << 'EOF'
# Daphne Configuration
# Edit these values before starting the service

# Google AI (required - for Marvin/Gemini)
GOOGLE_API_KEY=your_google_api_key_here

# Graphiti MCP Server (required)
GRAPHITI_MCP_URL=http://localhost:8082/mcp

# Twilio SMS (optional - for SMS interface)
# TWILIO_ACCOUNT_SID=ACxxxxxxxxxxxxxx
# TWILIO_AUTH_TOKEN=your_auth_token
# TWILIO_PHONE_NUMBER=+1234567890

# Server
SMS_WEBHOOK_HOST=0.0.0.0
SMS_WEBHOOK_PORT=8080

# Chat frontend auth
# CHAT_AUTH_SECRET=your-secret-for-signing-tokens
# CHAT_ALLOWED_PHONES=+61412345678
EOF
    echo ""
    echo "⚠️  IMPORTANT: Edit $INSTALL_DIR/.env with your credentials!"
    echo ""
fi

# Sync dependencies with uv
echo "Syncing dependencies..."
cd "$INSTALL_DIR"
uv sync --extra twilio

# Remove old services if they exist
if [[ -f /etc/systemd/system/daphne-webhooks.service ]]; then
    echo "Removing old daphne-webhooks service..."
    systemctl stop daphne-webhooks 2>/dev/null || true
    systemctl disable daphne-webhooks 2>/dev/null || true
    rm -f /etc/systemd/system/daphne-webhooks.service
fi

# Install systemd service
echo "Installing systemd service..."
cp "$SCRIPT_DIR/daphne.service" /etc/systemd/system/

# Reload systemd
systemctl daemon-reload

echo ""
echo "=== Installation Complete ==="
echo ""
echo "Next steps:"
echo ""
echo "1. Edit configuration:"
echo "   sudo nano $INSTALL_DIR/.env"
echo ""
echo "2. Ensure Graphiti MCP is running"
echo ""
echo "3. Start service:"
echo "   sudo systemctl start daphne"
echo ""
echo "4. Enable on boot:"
echo "   sudo systemctl enable daphne"
echo ""
echo "5. Check status:"
echo "   sudo systemctl status daphne"
echo ""
echo "6. View logs:"
echo "   sudo journalctl -u daphne -f"
echo ""
