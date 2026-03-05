#!/bin/bash
set -e

# Daphne Service Uninstaller
# Run as root: sudo ./uninstall-service.sh

INSTALL_DIR="/opt/daphne"

echo "=== Daphne Service Uninstaller ==="
echo ""

if [[ $EUID -ne 0 ]]; then
   echo "This script must be run as root"
   exit 1
fi

read -p "This will stop and remove the Daphne service. Continue? [y/N] " -n 1 -r
echo
if [[ ! $REPLY =~ ^[Yy]$ ]]; then
    echo "Aborted."
    exit 0
fi

# Stop and disable service
echo "Stopping service..."
systemctl stop daphne 2>/dev/null || true
systemctl disable daphne 2>/dev/null || true

# Clean up legacy service if present
systemctl stop daphne-webhooks 2>/dev/null || true
systemctl disable daphne-webhooks 2>/dev/null || true
rm -f /etc/systemd/system/daphne-webhooks.service

# Remove service file
echo "Removing service file..."
rm -f /etc/systemd/system/daphne.service
systemctl daemon-reload

# Ask about data
read -p "Remove $INSTALL_DIR (includes .env and reminders.db)? [y/N] " -n 1 -r
echo
if [[ $REPLY =~ ^[Yy]$ ]]; then
    rm -rf "$INSTALL_DIR"
    echo "Removed $INSTALL_DIR"
fi

echo ""
echo "=== Uninstall Complete ==="
echo ""
echo "Note: Graphiti MCP and its data were not touched."
