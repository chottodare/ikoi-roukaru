#!/bin/bash
# Ikoi Rōkaru Launcher (イコイ. ローカル)

PORT=1401
CODE_DIR="$(dirname "$0")"
DATA_DIR="/mnt/data/cold/youtube-thumbnails/videos"
APP_NAME="Ikoi Rōkaru"

# Export DATA_DIR for serve.py
export IKOI_DATA_DIR="$DATA_DIR"

# Get Tailscale IP
TAILSCALE_IP=$(tailscale ip -4 2>/dev/null || echo "localhost")

# Check if data directory exists
if [ ! -d "$DATA_DIR" ]; then
    echo "⚠️  Data directory not found: $DATA_DIR"
    echo "   Please ensure the COLD storage is mounted."
    exit 1
fi

# Check if port is in use
if ss -tuln 2>/dev/null | grep -q ":$PORT " || netstat -tuln 2>/dev/null | grep -q ":$PORT "; then
    echo "✓ $APP_NAME is already running!"
    echo ""
    echo "  Local:     http://localhost:$PORT"
    echo "  Tailscale: http://$TAILSCALE_IP:$PORT"
    echo "  Code:      $CODE_DIR"
    echo "  Data:      $DATA_DIR"
    echo ""
else
    echo "Starting $APP_NAME..."
    cd "$CODE_DIR"
    python3 serve.py &
    sleep 2
    echo ""
    echo "✓ $APP_NAME started!"
    echo ""
    echo "  Local:     http://localhost:$PORT"
    echo "  Tailscale: http://$TAILSCALE_IP:$PORT"
    echo "  Code:      $CODE_DIR"
    echo "  Data:      $DATA_DIR"
    echo ""
fi
