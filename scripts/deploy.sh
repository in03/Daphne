#!/bin/bash
# Simple deployment script for Daphne
# Usage: ./scripts/deploy.sh [restart|stop|start|status]

set -e

APP_DIR="/home/daphne/daphne"
SERVICES=("daphne-mcp.service" "daphne-webhooks.service")

case "${1:-restart}" in
    restart)
        echo "Restarting Daphne services..."
        cd "$APP_DIR"
        git pull
        # Install/update dependencies if needed
        if command -v uv &> /dev/null; then
            uv sync
        else
            source .venv/bin/activate 2>/dev/null || python3 -m venv .venv
            source .venv/bin/activate
            pip install -e . --quiet
        fi
        systemctl restart "${SERVICES[@]}"
        echo "Services restarted"
        ;;
    start)
        echo "Starting Daphne services..."
        systemctl start "${SERVICES[@]}"
        ;;
    stop)
        echo "Stopping Daphne services..."
        systemctl stop "${SERVICES[@]}"
        ;;
    status)
        echo "Daphne services status:"
        for service in "${SERVICES[@]}"; do
            systemctl status "$service" --no-pager -l || true
        done
        ;;
    logs)
        service="${2:-daphne-mcp.service}"
        journalctl -u "$service" -f
        ;;
    *)
        echo "Usage: $0 [restart|start|stop|status|logs [service]]"
        echo "  restart - Pull latest code and restart services (default)"
        echo "  start   - Start services"
        echo "  stop    - Stop services"
        echo "  status  - Show service status"
        echo "  logs    - Follow logs (optionally specify service name)"
        exit 1
        ;;
esac
