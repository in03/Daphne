#!/bin/bash
# Daphne Update Script
# Run with: bash scripts/update.sh
# Or from server: bash /root/daphne/scripts/update.sh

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
cp -r "$PROJECT_DIR/src" "$INSTALL_DIR/"
cp "$PROJECT_DIR/pyproject.toml" "$INSTALL_DIR/"
cp "$PROJECT_DIR/README.md" "$INSTALL_DIR/"
cp "$PROJECT_DIR/uv.lock" "$INSTALL_DIR/" 2>/dev/null || true

# Sync dependencies
echo "Syncing dependencies..."
cd "$INSTALL_DIR"
uv sync

# Restart services
echo "Restarting services..."
systemctl restart daphne daphne-webhooks

echo ""
echo "=== Update Complete ==="
systemctl status daphne daphne-webhooks --no-pager
