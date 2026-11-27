#!/bin/bash

# Harvey AI - Complete Launch Script
# Starts backend, ngrok, and opens the browser automatically

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$SCRIPT_DIR"

# Colors for output
RED='\033[0;31m'
GREEN='\033[0;32m'
YELLOW='\033[1;33m'
NC='\033[0m' # No Color

echo -e "${RED}"
echo "╔═══════════════════════════════════════╗"
echo "║         HARVEY AI LAUNCHER            ║"
echo "║      Voice Assistant System           ║"
echo "╚═══════════════════════════════════════╝"
echo -e "${NC}"

# Function to check if a process is running
is_running() {
    pgrep -f "$1" > /dev/null 2>&1
}

# Function to wait for service
wait_for_service() {
    local url=$1
    local name=$2
    local max_attempts=30
    local attempt=0

    echo -e "${YELLOW}⏳ Waiting for $name to start...${NC}"
    while [ $attempt -lt $max_attempts ]; do
        if curl -s "$url" > /dev/null 2>&1; then
            echo -e "${GREEN}✅ $name is ready!${NC}"
            return 0
        fi
        attempt=$((attempt + 1))
        sleep 1
    done
    echo -e "${RED}❌ $name failed to start${NC}"
    return 1
}

# Only one Harvey can use the GPU at a time: stop Harvey Voice (PersonaPlex) if it's running
if pgrep -f "python -m moshi[.]server" > /dev/null 2>&1; then
    echo -e "${YELLOW}Harvey Voice is running - shutting it down to free the GPU...${NC}"
    pkill -TERM -f "python -m moshi[.]server"
    for i in $(seq 1 15); do pgrep -f "python -m moshi[.]server" > /dev/null 2>&1 || break; sleep 1; done
    pkill -KILL -f "python -m moshi[.]server" 2>/dev/null
    echo -e "${GREEN}Harvey Voice stopped.${NC}"
fi

# Check if backend is already running
if is_running "python.*main.py"; then
    echo -e "${YELLOW}⚠️  Backend server already running${NC}"
    pgrep -f "python.*main.py" | head -1 > /tmp/harvey_backend.pid
else
    echo -e "${YELLOW}🚀 Starting Harvey backend server...${NC}"
    cd backend
    source venv/bin/activate
    nohup python main.py > /tmp/harvey_server.log 2>&1 &
    BACKEND_PID=$!
    echo $BACKEND_PID > /tmp/harvey_backend.pid
    echo -e "${GREEN}✅ Backend started (PID: $BACKEND_PID)${NC}"
    cd ..

    # Wait for backend to be ready
    sleep 3
fi

# Determine access URL - try ngrok, fall back to localhost
HARVEY_URL="http://localhost:8765"
LOCAL_IP=$(hostname -I 2>/dev/null | awk '{print $1}')
NGROK_URL=""

# Only attempt ngrok if the binary exists and we have internet
if [ -f ~/ngrok ] || command -v ngrok &>/dev/null; then
    if is_running "ngrok.*http"; then
        echo -e "${YELLOW}Ngrok already running${NC}"
    else
        echo -e "${YELLOW}Attempting ngrok tunnel (optional)...${NC}"
        nohup ~/ngrok http http://localhost:8765 > /tmp/ngrok.log 2>&1 &
        NGROK_PID=$!
        echo $NGROK_PID > /tmp/harvey_ngrok.pid
        sleep 3
    fi

    # Try to get ngrok URL (quick, don't block long)
    attempt=0
    while [ -z "$NGROK_URL" ] && [ $attempt -lt 5 ]; do
        NGROK_URL=$(curl -s --connect-timeout 2 http://localhost:4040/api/tunnels 2>/dev/null | python3 -c "import sys, json; data = json.load(sys.stdin); print(data['tunnels'][0]['public_url'] if data.get('tunnels') else '')" 2>/dev/null)
        if [ -z "$NGROK_URL" ]; then
            attempt=$((attempt + 1))
            sleep 1
        fi
    done
fi

# Set the URL to use - prefer ngrok if available, otherwise localhost
if [ -n "$NGROK_URL" ]; then
    HARVEY_URL="$NGROK_URL"
    echo -e "${GREEN}Ngrok tunnel active${NC}"
else
    echo -e "${YELLOW}Running in offline/local mode (no ngrok)${NC}"
fi

echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
echo -e "${GREEN}HARVEY iO IS LIVE!${NC}"
echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"
if [ -n "$NGROK_URL" ]; then
    echo -e "${YELLOW}Public URL:${NC}  ${GREEN}$NGROK_URL${NC}"
    echo -e "${YELLOW}Dashboard:${NC}   http://localhost:4040"
fi
echo -e "${YELLOW}Local URL:${NC}   ${GREEN}http://localhost:8765${NC}"
if [ -n "$LOCAL_IP" ]; then
    echo -e "${YELLOW}Network URL:${NC} ${GREEN}http://${LOCAL_IP}:8765${NC}"
fi
echo -e "${YELLOW}Server Logs:${NC} /tmp/harvey_server.log"
echo -e "${GREEN}━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━${NC}"

# Save URL for later reference
echo "$HARVEY_URL" > /tmp/harvey_url.txt

# Open browser
echo -e "${YELLOW}Opening browser...${NC}"
xdg-open "$HARVEY_URL" 2>/dev/null || \
    firefox "$HARVEY_URL" 2>/dev/null || \
    google-chrome "$HARVEY_URL" 2>/dev/null || \
    chromium "$HARVEY_URL" 2>/dev/null &

echo ""
echo -e "${GREEN}Harvey is ready to use!${NC}"
echo -e "${YELLOW}To stop Harvey, run: ${NC}./stop_harvey.sh"
echo ""
echo -e "${YELLOW}Press Ctrl+C to close this window (Harvey will keep running)${NC}"
echo ""

# Keep script alive to show status
trap "echo -e '${YELLOW}\nLauncher closed. Harvey is still running.${NC}'; exit 0" INT TERM

# Monitor: exit (closing this window) once the backend stops, e.g. after the kill switch in the UI
BACKEND_PID=$(cat /tmp/harvey_backend.pid 2>/dev/null)
TICK=0
while true; do
    sleep 2
    if [ -n "$BACKEND_PID" ] && ! kill -0 "$BACKEND_PID" 2>/dev/null; then
        echo -e "${YELLOW}[$(date +'%H:%M:%S')] Harvey iO backend has stopped.${NC}"
        if [ -f /tmp/harvey_ngrok.pid ]; then
            kill "$(cat /tmp/harvey_ngrok.pid)" 2>/dev/null
            rm -f /tmp/harvey_ngrok.pid
        fi
        rm -f /tmp/harvey_backend.pid
        echo -e "${GREEN}Harvey iO is off. This window will close.${NC}"
        sleep 3
        exit 0
    fi
    TICK=$((TICK + 1))
    if [ $((TICK % 15)) -eq 0 ] && [ -f /tmp/harvey_url.txt ]; then
        echo -e "${GREEN}[$(date +'%H:%M:%S')] Harvey running at: $(cat /tmp/harvey_url.txt)${NC}"
    fi
done
