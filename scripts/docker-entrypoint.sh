#!/bin/bash
set -e

# Entrypoint script for Penguin Overlord
# Checks data directory permissions before starting the bot

# Color codes for output
RED='\033[0;31m'
YELLOW='\033[1;33m'
GREEN='\033[0;32m'
CYAN='\033[0;36m'
NC='\033[0m' # No Color

echo -e "${GREEN}[Penguin Overlord] Starting entrypoint script...${NC}"

# Check if /app/data directory exists and is writable
if [ -d "/app/data" ]; then
    if [ ! -w "/app/data" ]; then
        echo -e "${RED}╔════════════════════════════════════════════════════════════════╗${NC}"
        echo -e "${RED}║           PERMISSION ERROR: /app/data NOT WRITABLE            ║${NC}"
        echo -e "${RED}╚════════════════════════════════════════════════════════════════╝${NC}"
        echo ""
        echo -e "${YELLOW}State persistence (XKCD, comics, news tracking) will fail!${NC}"
        echo ""
        echo -e "${CYAN}Container user:${NC}"
        id
        echo ""
        echo -e "${CYAN}/app/data ownership:${NC}"
        ls -ld /app/data
        echo ""
        echo -e "${GREEN}═══════════════════════════ FIX ════════════════════════════════${NC}"
        echo -e "${YELLOW}On the HOST machine, run:${NC}"
        echo ""
        
        # Get the numeric UID/GID
        PENGUIN_UID=$(id -u)
        PENGUIN_GID=$(id -g)
        
        if [ -n "$PENGUIN_UID" ] && [ -n "$PENGUIN_GID" ]; then
            echo -e "${CYAN}  # Docker - fix permissions for existing named volume:${NC}"
            echo -e "  docker run --rm -v penguin-overlord_penguin-data:/data docker.io/library/alpine:latest chown -R ${PENGUIN_UID}:${PENGUIN_GID} /data"
            echo ""
            echo -e "${CYAN}  # Docker - OR if using a host bind mount (./data):${NC}"
            echo -e "  sudo chown -R ${PENGUIN_UID}:${PENGUIN_GID} ./data"
            echo -e "  docker compose restart   # or: docker-compose restart"
            echo ""
            echo -e "${CYAN}  # Rootless Podman / Quadlet - map your host user to ${PENGUIN_UID}:${PENGUIN_GID} and label SELinux:${NC}"
            echo -e "  # Use UserNS=keep-id:uid=${PENGUIN_UID},gid=${PENGUIN_GID} and mount ./data:/app/data:z"
            echo -e "  # If files are owned by a subordinate UID from a prior run, reset with podman unshare:"
            echo -e "  podman unshare chown -R 0:0 ./data"
            echo -e "  systemctl --user restart penguin-overlord.service"
        fi
        
        echo ""
        echo -e "${YELLOW}See: docs/deployment/DOCKER_VOLUME_PERMISSIONS.md and docs/deployment/PODMAN.md${NC}"
        echo -e "${GREEN}════════════════════════════════════════════════════════════════${NC}"
        echo ""
    else
        echo -e "${GREEN}[✓] /app/data is writable${NC}"
    fi
else
    echo -e "${YELLOW}[WARNING] /app/data directory does not exist, creating...${NC}"
    mkdir -p /app/data 2>/dev/null || {
        echo -e "${RED}[ERROR] Cannot create /app/data - permission denied${NC}"
    }
fi

# Start the application
echo -e "${GREEN}[Penguin Overlord] Starting application...${NC}"
echo ""

# If no arguments provided, default to running the bot
if [ $# -eq 0 ]; then
    exec python -u penguin-overlord/bot.py
else
    # Pass through the command (for runners like xkcd_runner.py, news_runner.py, etc.)
    exec "$@"
fi
