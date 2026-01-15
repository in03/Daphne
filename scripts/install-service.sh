#!/bin/bash
set -e

# Daphne Service Installer
# Run as root: sudo ./install-service.sh

INSTALL_DIR="/opt/daphne"
SERVICE_USER="daphne"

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

# Create service user if doesn't exist
if ! id "$SERVICE_USER" &>/dev/null; then
    echo "Creating service user: $SERVICE_USER"
    useradd --system --no-create-home --shell /bin/false "$SERVICE_USER"
fi

# Create install directory
echo "Setting up $INSTALL_DIR..."
mkdir -p "$INSTALL_DIR"

# Copy project files (assumes we're running from project root)
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

echo "Copying project files from $PROJECT_DIR..."
cp -r "$PROJECT_DIR/src" "$INSTALL_DIR/"
cp "$PROJECT_DIR/pyproject.toml" "$INSTALL_DIR/"
cp "$PROJECT_DIR/uv.lock" "$INSTALL_DIR/" 2>/dev/null || true

# Create .env if doesn't exist
if [[ ! -f "$INSTALL_DIR/.env" ]]; then
    echo "Creating .env template..."
    cat > "$INSTALL_DIR/.env" << 'EOF'
# Daphne Configuration
# Edit these values before starting the service

# ElevenLabs (required)
ELEVENLABS_API_KEY=your_api_key_here
ELEVENLABS_AGENT_ID=your_agent_id_here

# Neo4j (adjust as needed)
NEO4J_URI=bolt://localhost:7687
NEO4J_USERNAME=neo4j
NEO4J_PASSWORD=your_password_here
NEO4J_DATABASE=neo4j

# MCP Server
MCP_SERVER_HOST=0.0.0.0
MCP_SERVER_PORT=8000

# Webhook Server
WEBHOOK_HOST=0.0.0.0
WEBHOOK_PORT=8001

# Twilio (optional, for SMS)
# TWILIO_ACCOUNT_SID=your_sid
# TWILIO_AUTH_TOKEN=your_token
# TWILIO_PHONE_NUMBER=+1234567890
EOF
    echo ""
    echo "⚠️  IMPORTANT: Edit $INSTALL_DIR/.env with your credentials!"
    echo ""
fi

# Create virtual environment and install dependencies
echo "Creating virtual environment..."
cd "$INSTALL_DIR"
uv venv .venv
uv pip install -e .

# Set ownership
chown -R "$SERVICE_USER:$SERVICE_USER" "$INSTALL_DIR"

# Install systemd services
echo "Installing systemd services..."
cp "$SCRIPT_DIR/daphne.service" /etc/systemd/system/
cp "$SCRIPT_DIR/daphne-webhooks.service" /etc/systemd/system/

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
echo "2. Ensure Neo4j is running:"
echo "   sudo systemctl status neo4j"
echo ""
echo "3. Start services:"
echo "   sudo systemctl start daphne"
echo "   sudo systemctl start daphne-webhooks"
echo ""
echo "4. Enable on boot:"
echo "   sudo systemctl enable daphne"
echo "   sudo systemctl enable daphne-webhooks"
echo ""
echo "5. Check status:"
echo "   sudo systemctl status daphne"
echo "   sudo systemctl status daphne-webhooks"
echo ""
echo "6. View logs:"
echo "   sudo journalctl -u daphne -f"
echo "   sudo journalctl -u daphne-webhooks -f"
echo ""
