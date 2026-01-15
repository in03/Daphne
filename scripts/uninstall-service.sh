#!/bin/bash
set -e

# Daphne Service Uninstaller
# Run as root: sudo ./uninstall-service.sh

INSTALL_DIR="/opt/daphne"
SERVICE_USER="daphne"

echo "=== Daphne Service Uninstaller ==="
echo ""

if [[ $EUID -ne 0 ]]; then
   echo "This script must be run as root"
   exit 1
fi

read -p "This will stop and remove Daphne services. Continue? [y/N] " -n 1 -r
echo
if [[ ! $REPLY =~ ^[Yy]$ ]]; then
    echo "Aborted."
    exit 0
fi

# Stop and disable services
echo "Stopping services..."
systemctl stop daphne-webhooks 2>/dev/null || true
systemctl stop daphne 2>/dev/null || true
systemctl disable daphne-webhooks 2>/dev/null || true
systemctl disable daphne 2>/dev/null || true

# Remove service files
echo "Removing service files..."
rm -f /etc/systemd/system/daphne.service
rm -f /etc/systemd/system/daphne-webhooks.service
systemctl daemon-reload

# Ask about data
read -p "Remove $INSTALL_DIR (includes .env)? [y/N] " -n 1 -r
echo
if [[ $REPLY =~ ^[Yy]$ ]]; then
    rm -rf "$INSTALL_DIR"
    echo "Removed $INSTALL_DIR"
fi

# Ask about user
read -p "Remove service user '$SERVICE_USER'? [y/N] " -n 1 -r
echo
if [[ $REPLY =~ ^[Yy]$ ]]; then
    userdel "$SERVICE_USER" 2>/dev/null || true
    echo "Removed user $SERVICE_USER"
fi

echo ""
echo "=== Uninstall Complete ==="
echo ""
echo "Note: Neo4j and its data were not touched."
