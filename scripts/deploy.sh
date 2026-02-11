#!/bin/bash
# Simple deployment helper for Daphne
# Usage: ./scripts/deploy.sh [restart|stop|start|status|logs]

set -e

APP_DIR="/opt/daphne"
SERVICE="daphne.service"

case "${1:-restart}" in
    restart)
        echo "Restarting Daphne..."
        cd "$APP_DIR"
        git pull 2>/dev/null || true
        uv sync --extra twilio
        systemctl restart "$SERVICE"
        echo "Service restarted"
        ;;
    start)
        echo "Starting Daphne..."
        systemctl start "$SERVICE"
        ;;
    stop)
        echo "Stopping Daphne..."
        systemctl stop "$SERVICE"
        ;;
    status)
        systemctl status "$SERVICE" --no-pager -l || true
        ;;
    logs)
        journalctl -u "$SERVICE" -f
        ;;
    *)
        echo "Usage: $0 [restart|start|stop|status|logs]"
        echo "  restart - Pull latest code and restart (default)"
        echo "  start   - Start service"
        echo "  stop    - Stop service"
        echo "  status  - Show service status"
        echo "  logs    - Follow logs"
        exit 1
        ;;
esac
