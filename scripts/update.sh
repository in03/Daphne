#!/bin/bash
# Daphne Update Script
# Run with: sudo bash scripts/update.sh

set -e

INSTALL_DIR="/opt/daphne"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PROJECT_DIR="$(dirname "$SCRIPT_DIR")"

echo "=== Updating Daphne ==="

# Pull latest if we're in a git repo
if [[ -d "$PROJECT_DIR/.git" ]]; then
    echo "Pulling latest changes..."
    cd "$PROJECT_DIR"
    git pull
fi

# Copy source files (preserves .env)
echo "Copying source files..."
cp -r "$PROJECT_DIR/daphne" "$INSTALL_DIR/"
cp "$PROJECT_DIR/pyproject.toml" "$INSTALL_DIR/"
cp "$PROJECT_DIR/README.md" "$INSTALL_DIR/"
cp "$PROJECT_DIR/uv.lock" "$INSTALL_DIR/" 2>/dev/null || true

# Sync dependencies
echo "Syncing dependencies..."
cd "$INSTALL_DIR"
uv sync --extra twilio

# Update service file
cp "$SCRIPT_DIR/daphne.service" /etc/systemd/system/
systemctl daemon-reload

# Restart service
echo "Restarting service..."
systemctl restart daphne

echo ""
echo "=== Update Complete ==="
systemctl status daphne --no-pager
